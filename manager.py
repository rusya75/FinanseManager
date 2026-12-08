"""Бизнес-логика приложения: учёт операций, поиск, сортировка, статистика.

Класс не зависит ни от интерфейса, ни от формата файла: он получает хранилище
(BaseStorage) при создании. Благодаря этому логику можно тестировать отдельно.
"""

from datetime import datetime
from decimal import Decimal

from models import Expense, Income, create_transaction
from storage import StorageError

MAX_DELETED = 500  # сколько удалённых операций хранит корзина


class FinanceManager:
    def __init__(self, storage):
        self._storage = storage
        self._transactions = []
        self._deleted = []       # корзина: список пар (операция, время удаления)
        self._last_id = 0        # наибольший когда-либо выданный номер
        self.repaired_ids = 0    # сколько повторяющихся номеров исправлено при загрузке

    # ---------- служебные методы ----------

    def _fix_ids(self, transactions):
        """Гарантирует, что у всех операций есть уникальные номера, не занятые корзиной."""
        used = {t.transaction_id for t, _ in self._deleted}
        repaired = 0
        for transaction in transactions:
            if transaction.transaction_id is None or transaction.transaction_id in used:
                if transaction.transaction_id is not None:
                    repaired += 1
                self._last_id += 1
                transaction.transaction_id = self._last_id
            used.add(transaction.transaction_id)
        return repaired

    def _next_id(self):
        return self._last_id + 1

    def _apply(self, new_list, new_deleted=None, new_last_id=None):
        """Сохраняет новое состояние; если запись не удалась - возвращает прежнее."""
        old_list, old_deleted = self._transactions, self._deleted
        if new_last_id is not None and new_last_id > self._last_id:
            # счётчик только растёт и сохраняется первым: даже при неудачной записи
            # номер не будет выдан второй раз
            self._storage.save_last_id(new_last_id)
            self._last_id = new_last_id
        try:
            if new_deleted is not None:
                self._storage.save_deleted(new_deleted)
            self._storage.save(new_list)
        except StorageError:
            if new_deleted is not None:
                try:
                    self._storage.save_deleted(old_deleted)
                except StorageError:
                    pass
            raise
        self._transactions = new_list
        if new_deleted is not None:
            self._deleted = new_deleted

    # ---------- загрузка ----------

    def load(self):
        """Загружает данные из хранилища. Возвращает число пропущенных повреждённых строк."""
        transactions = self._storage.load()
        deleted = self._storage.load_deleted()
        self._deleted = deleted
        self._last_id = max(
            [self._storage.load_last_id()]
            + [t.transaction_id for t in transactions if t.transaction_id]
            + [t.transaction_id for t, _ in deleted]
        )
        self.repaired_ids = self._fix_ids(transactions)
        self._transactions = transactions
        return self._storage.skipped_rows

    @property
    def storage(self):
        return self._storage

    @property
    def transactions(self):
        return list(self._transactions)

    def count(self):
        return len(self._transactions)

    # ---------- операции над данными ----------

    def get(self, transaction_id):
        for transaction in self._transactions:
            if transaction.transaction_id == transaction_id:
                return transaction
        raise LookupError("Операция с номером {} не найдена.".format(transaction_id))

    def add(self, type_name, amount, category, description="", operation_date=None):
        new_id = self._next_id()
        transaction = create_transaction(type_name, amount, category, description, operation_date, new_id)
        self._apply(self._transactions + [transaction], new_last_id=new_id)
        return transaction

    def update(self, transaction_id, type_name, amount, category, description="", operation_date=None):
        self.get(transaction_id)  # выбросит LookupError, если записи нет
        updated = create_transaction(type_name, amount, category, description, operation_date, transaction_id)
        new_list = [updated if t.transaction_id == transaction_id else t for t in self._transactions]
        self._apply(new_list)
        return updated

    def _with_deleted(self, removed):
        """Возвращает корзину с добавленными операциями (старые записи вытесняются при переполнении)."""
        now = datetime.now().replace(microsecond=0)
        return (self._deleted + [(t, now) for t in removed])[-MAX_DELETED:]

    def delete(self, transaction_id):
        transaction = self.get(transaction_id)
        remaining = [t for t in self._transactions if t.transaction_id != transaction_id]
        self._apply(remaining, self._with_deleted([transaction]))

    def replace_all(self, transactions):
        """Заменяет все данные (например, демо-данными). Прежние операции не пропадают:
        перед заменой делается резервная копия, а сами операции попадают в корзину."""
        self._storage.backup("перед_заменой")
        new_list = list(transactions)
        first_id = self._last_id + 1  # новые номера, чтобы не пересечься с корзиной
        for offset, transaction in enumerate(new_list):
            transaction.transaction_id = first_id + offset
        self._apply(new_list, self._with_deleted(self._transactions), new_last_id=self._last_id + len(new_list))

    def clear(self):
        """Удаляет все операции: резервная копия + корзина."""
        self._storage.backup("перед_очисткой")
        self._apply([], self._with_deleted(self._transactions))

    # ---------- корзина ----------

    @property
    def deleted(self):
        """Удалённые операции, самые свежие сверху: список пар (операция, время удаления)."""
        return sorted(self._deleted, key=lambda item: item[1], reverse=True)

    def restore(self, transaction_id):
        for transaction, _ in self._deleted:
            if transaction.transaction_id == transaction_id:
                break
        else:
            raise LookupError("В корзине нет операции с номером {}.".format(transaction_id))
        remaining = [item for item in self._deleted if item[0].transaction_id != transaction_id]
        self._apply(self._transactions + [transaction], remaining)
        return transaction

    def restore_all(self):
        restored = [t for t, _ in self._deleted]
        self._apply(self._transactions + restored, [])
        return len(restored)

    def purge_deleted(self):
        self._apply(self._transactions, [])

    # ---------- поиск, фильтрация, сортировка ----------

    def search(self, type_name=None, category=None, query="", sort_by="date", descending=True):
        """Фильтрует по типу, категории и тексту (в описании и категории), затем сортирует."""
        query = (query or "").strip().lower()
        result = []
        for transaction in self._transactions:
            if type_name and transaction.TYPE != type_name:
                continue
            if category and transaction.category != category:
                continue
            if query and query not in (transaction.description + " " + transaction.category).lower():
                continue
            result.append(transaction)

        if sort_by == "amount":
            key = lambda t: (t.amount, t.transaction_id)
        elif sort_by == "category":
            key = lambda t: (t.category.lower(), t.transaction_id)
        else:
            key = lambda t: (t.operation_date, t.transaction_id)
        return sorted(result, key=key, reverse=descending)

    # ---------- статистика ----------

    def total(self, type_name):
        return sum((t.amount for t in self._transactions if t.TYPE == type_name), Decimal("0.00"))

    def total_income(self):
        return self.total(Income.TYPE)

    def total_expenses(self):
        return self.total(Expense.TYPE)

    def balance(self):
        return sum((t.signed_amount for t in self._transactions), Decimal("0.00"))

    def totals_by_category(self, type_name):
        """Список (категория, сумма), отсортированный по убыванию суммы."""
        sums = {}
        for transaction in self._transactions:
            if transaction.TYPE == type_name:
                sums[transaction.category] = sums.get(transaction.category, Decimal("0.00")) + transaction.amount
        return sorted(sums.items(), key=lambda item: item[1], reverse=True)
