"""Хранение данных.

BaseStorage - абстрактный интерфейс хранилища (абстракция).
CsvStorage - реализация на CSV-файле. Менеджер работает только с интерфейсом BaseStorage,
поэтому CSV можно заменить на SQLite или JSON, не меняя остальной код.

Кроме списка операций хранилище отвечает за:
- резервные копии (папка backups рядом с файлом данных);
- корзину удалённых операций (отдельный файл *_deleted.csv);
- счётчик идентификаторов (файл *.meta.json), чтобы номера не использовались повторно;
- защиту от одновременной записи из двух копий программы (файл блокировки и проверка
  изменения файла другой программой).
"""

import csv
import io
import json
import os
import re
import shutil
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from models import transaction_from_row

REQUIRED_COLUMNS = ("type", "amount", "category", "date")
FORMULA_CHARS = "=+-@\t\r"  # с этих символов Excel начинает формулу


class StorageError(Exception):
    """Ошибка чтения или записи данных."""


class StorageConflictError(StorageError):
    """Файл данных был изменён другой программой (Excel, вторая копия программы)."""


class AlreadyRunningError(StorageError):
    """Программа с этим файлом данных уже запущена."""


# ---------------------------------------------------------------------------
# Защита от «формул» в ячейках CSV (CSV-инъекция)
# ---------------------------------------------------------------------------

def escape_cell(text):
    """Если текст начинается как формула Excel, ставит перед ним апостроф."""
    if text and (text[0] in FORMULA_CHARS or (text[0] == "'" and len(text) > 1 and text[1] in FORMULA_CHARS + "'")):
        return "'" + text
    return text


def unescape_cell(text):
    """Обратное преобразование для escape_cell: снимает апостроф, поставленный программой."""
    if text and len(text) > 1 and text[0] == "'" and text[1] in FORMULA_CHARS + "'":
        return text[1:]
    return text


# ---------------------------------------------------------------------------
# Блокировка от второго экземпляра программы
# ---------------------------------------------------------------------------

def _pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class InstanceLock:
    """Файл блокировки с номером процесса. Устаревшая блокировка (процесса уже нет) снимается сама."""

    def __init__(self, path):
        self.path = Path(path)
        self._held = False

    def _read_pid(self):
        try:
            return int(self.path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0

    def acquire(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise StorageError("Не удалось создать папку данных: {}".format(error))
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = self._read_pid()
                if pid and pid != os.getpid() and _pid_alive(pid):
                    raise AlreadyRunningError(
                        "Программа уже запущена (процесс {}). Закройте другое окно или, если "
                        "программа точно не работает, удалите файл {}.".format(pid, self.path)
                    )
                try:
                    os.remove(str(self.path))  # блокировка осталась после аварийного завершения
                except OSError as error:
                    raise AlreadyRunningError("Не удалось снять старую блокировку {}: {}".format(self.path, error))
                continue
            except OSError as error:
                raise StorageError("Не удалось создать файл блокировки {}: {}".format(self.path, error))
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(str(os.getpid()))
            self._held = True
            return
        raise AlreadyRunningError("Не удалось получить блокировку {}.".format(self.path))

    def release(self):
        if self._held:
            try:
                os.remove(str(self.path))
            except OSError:
                pass
            self._held = False


# ---------------------------------------------------------------------------
# Интерфейс хранилища
# ---------------------------------------------------------------------------

class BaseStorage(ABC):
    def __init__(self):
        self.skipped_rows = 0       # сколько повреждённых строк пропущено при последней загрузке
        self.skipped_details = []   # описание первых пропущенных строк
        self.last_backup = None     # путь к последней созданной резервной копии

    @abstractmethod
    def load(self):
        """Возвращает список операций."""

    @abstractmethod
    def save(self, transactions):
        """Сохраняет список операций."""

    # Необязательные возможности: у простых хранилищ они ничего не делают.
    def load_last_id(self):
        return 0

    def save_last_id(self, value):
        pass

    def load_deleted(self):
        return []

    def save_deleted(self, items):
        pass

    def backup(self, reason=""):
        return None

    def check_writable(self):
        return None


# ---------------------------------------------------------------------------
# Хранилище на CSV
# ---------------------------------------------------------------------------

class CsvStorage(BaseStorage):
    FIELDS = ["id", "type", "amount", "category", "description", "date"]
    BACKUP_INTERVAL = 60  # не чаще одной автоматической копии в минуту

    def __init__(self, path, max_backups=30):
        super().__init__()
        self.path = Path(path)
        self.max_backups = max_backups
        self.meta_path = self.path.with_name(self.path.name + ".meta.json")
        self.deleted_path = self.path.with_name(self.path.stem + "_deleted.csv")
        self.backup_dir = self.path.parent / "backups"
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._stamp = None
        self._stamp_known = False
        self._blocked = None
        self._last_auto_backup = 0.0

    # ---------- служебное ----------

    def make_lock(self):
        return InstanceLock(self.lock_path)

    def _current_stamp(self):
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _remember_stamp(self):
        self._stamp = self._current_stamp()
        self._stamp_known = True

    @staticmethod
    def _detect_delimiter(header_line):
        # Excel в русской локали сохраняет CSV с точкой с запятой
        counts = {d: header_line.count(d) for d in (",", ";", "\t")}
        best = max(counts, key=counts.get)
        return best if counts[best] else ","

    @staticmethod
    def _write_rows(path, header, rows):
        temp_path = path.with_name(path.name + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(temp_path, "w", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(header)
                writer.writerows(rows)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)  # атомарная подмена: файл либо старый, либо новый целиком
        except OSError:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise

    @staticmethod
    def _protect_row(row):
        row = list(row)
        row[3] = escape_cell(row[3])  # category
        row[4] = escape_cell(row[4])  # description
        return row

    # ---------- резервные копии ----------

    def backup(self, reason=""):
        """Копирует файл данных в папку backups. Возвращает путь копии или None, если файла нет."""
        if not self.path.exists():
            return None
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        suffix = "_" + reason if reason else ""
        target = self.backup_dir / "{}_{}{}.csv".format(self.path.stem, stamp, suffix)
        counter = 1
        while target.exists():
            counter += 1
            target = self.backup_dir / "{}_{}{}_{}.csv".format(self.path.stem, stamp, suffix, counter)
        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.path, target)
            self._rotate_backups()
        except OSError as error:
            raise StorageError("Не удалось создать резервную копию {}: {}".format(target, error))
        self.last_backup = target
        return target

    def _rotate_backups(self):
        copies = sorted(self.backup_dir.glob(self.path.stem + "_*.csv"), key=lambda p: (p.stat().st_mtime, p.name))
        for old in copies[:-self.max_backups] if self.max_backups else []:
            try:
                old.unlink()
            except OSError:
                pass

    def list_backups(self):
        if not self.backup_dir.exists():
            return []
        return sorted(self.backup_dir.glob(self.path.stem + "_*.csv"), reverse=True)

    def _auto_backup(self):
        now = time.time()
        if self.path.exists() and now - self._last_auto_backup >= self.BACKUP_INTERVAL:
            self.backup("auto")
            self._last_auto_backup = now

    # ---------- чтение ----------

    @staticmethod
    def _read_text(path):
        data = path.read_bytes()
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data.decode("cp1251")  # Excel в Windows часто сохраняет CSV в этой кодировке

    def load(self):
        self.skipped_rows = 0
        self.skipped_details = []
        self._blocked = None
        try:
            return self._load()
        except StorageError as error:
            # если файл не удалось прочитать, запись заблокирована: иначе новая операция
            # перезаписала бы файл и стёрла старые данные
            self._blocked = self._blocked or str(error)
            raise

    def _load(self):
        if not self.path.exists():
            self._remember_stamp()
            return []

        try:
            text = self._read_text(self.path)
        except (OSError, UnicodeDecodeError) as error:
            raise StorageError("Не удалось прочитать файл {}: {}".format(self.path, error))

        transactions = []
        try:
            header_line = text.split("\n", 1)[0]
            reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=self._detect_delimiter(header_line))
            names = [(name or "").strip().lower() for name in (reader.fieldnames or [])]
            missing = [c for c in REQUIRED_COLUMNS if c not in names]
            if missing:
                self._blocked = (
                    "Файл {} имеет неверную структуру (нет столбцов: {}). Данные не загружены, "
                    "файл не изменён. Исправьте файл и перезагрузите данные."
                ).format(self.path, ", ".join(missing))
                raise StorageError(self._blocked)
            reader.fieldnames = names
            for row in reader:
                row = {k: v for k, v in row.items() if k}
                for key in ("category", "description"):
                    if row.get(key):
                        row[key] = unescape_cell(row[key])
                try:
                    transactions.append(transaction_from_row(row))
                except (KeyError, TypeError, ValueError) as error:
                    self.skipped_rows += 1
                    if len(self.skipped_details) < 20:
                        self.skipped_details.append("строка {}: {}".format(reader.line_num, error))
        except csv.Error as error:
            raise StorageError("Не удалось разобрать файл {}: {}".format(self.path, error))

        if self.skipped_rows:
            # исходный файл с «плохими» строками сохраняем, чтобы их можно было исправить вручную
            self.backup("повреждённые_строки")
        self._remember_stamp()
        return transactions

    # ---------- запись ----------

    def save(self, transactions):
        if self._blocked:
            raise StorageError("Запись заблокирована: " + self._blocked)
        if self._stamp_known and self._current_stamp() != self._stamp:
            raise StorageConflictError(
                "Файл данных {} был изменён другой программой (например, Excel) или второй копией "
                "этой программы. Чтобы не потерять чужие изменения, запись остановлена.".format(self.path)
            )
        try:
            self._auto_backup()
            self._write_rows(self.path, self.FIELDS, (self._protect_row(t.to_row()) for t in transactions))
        except PermissionError as error:
            raise StorageError("Нет прав на запись в {}: {}".format(self.path.parent, error))
        except OSError as error:
            raise StorageError("Не удалось сохранить файл {}: {}".format(self.path, error))
        self._remember_stamp()

    def check_writable(self):
        """Возвращает текст проблемы, если записывать данные нельзя, иначе None."""
        folder = self.path.parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return "Не удалось создать папку данных {}: {}".format(folder, error)
        if not os.access(str(folder), os.W_OK) or (self.path.exists() and not os.access(str(self.path), os.W_OK)):
            return "Нет прав на запись в {}. Изменения не будут сохраняться.".format(self.path)
        return None

    # ---------- счётчик идентификаторов ----------

    def load_last_id(self):
        try:
            return max(0, int(json.loads(self.meta_path.read_text(encoding="utf-8")).get("last_id", 0)))
        except (OSError, ValueError, AttributeError, TypeError):
            return 0

    def save_last_id(self, value):
        temp_path = self.meta_path.with_name(self.meta_path.name + ".tmp")
        try:
            self.meta_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.write_text(json.dumps({"last_id": int(value)}), encoding="utf-8")
            os.replace(temp_path, self.meta_path)
        except PermissionError as error:
            raise StorageError("Нет прав на запись в {}: {}".format(self.meta_path.parent, error))
        except OSError as error:
            raise StorageError("Не удалось сохранить счётчик номеров {}: {}".format(self.meta_path, error))

    # ---------- корзина удалённых операций ----------

    def load_deleted(self):
        if not self.deleted_path.exists():
            return []
        items = []
        try:
            with open(self.deleted_path, newline="", encoding="utf-8-sig") as file:
                for row in csv.DictReader(file):
                    try:
                        for key in ("category", "description"):
                            if row.get(key):
                                row[key] = unescape_cell(row[key])
                        deleted_at = datetime.strptime(row["deleted_at"], "%Y-%m-%d %H:%M:%S")
                        items.append((transaction_from_row(row), deleted_at))
                    except (KeyError, TypeError, ValueError):
                        continue
        except (OSError, UnicodeDecodeError, csv.Error) as error:
            raise StorageError("Не удалось прочитать корзину {}: {}".format(self.deleted_path, error))
        return items

    def save_deleted(self, items):
        rows = (
            self._protect_row(t.to_row()) + [deleted_at.strftime("%Y-%m-%d %H:%M:%S")]
            for t, deleted_at in items
        )
        try:
            self._write_rows(self.deleted_path, self.FIELDS + ["deleted_at"], rows)
        except PermissionError as error:
            raise StorageError("Нет прав на запись в {}: {}".format(self.deleted_path.parent, error))
        except OSError as error:
            raise StorageError("Не удалось сохранить корзину {}: {}".format(self.deleted_path, error))
