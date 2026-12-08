"""Автоматические тесты логики приложения (без графического интерфейса).

Запуск:  python -m unittest -v
"""

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

import manager as manager_module
import storage as storage_module
from manager import FinanceManager
from models import Expense, Income, Transaction, ValidationError, create_transaction
from storage import (AlreadyRunningError, BaseStorage, CsvStorage, InstanceLock, StorageConflictError,
                     StorageError, escape_cell, unescape_cell)

DEMO_FILE = Path(__file__).resolve().parent / "data" / "demo_transactions.csv"
HEADER = "id,type,amount,category,description,date\n"


class FinanceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data.csv"
        self.manager = FinanceManager(CsvStorage(self.path))
        self.manager.load()

    def new_manager(self):
        manager = FinanceManager(CsvStorage(self.path))
        manager.load()
        return manager


class TestAddAndStatistics(FinanceTestCase):
    def test_add_income_and_expense_update_totals(self):
        self.manager.add("Доход", "15000", "Стипендия", "Стипендия")
        self.manager.add("Расход", "450,50", "Еда", "Обед")
        self.assertEqual(self.manager.total_income(), Decimal("15000.00"))
        self.assertEqual(self.manager.total_expenses(), Decimal("450.50"))
        self.assertEqual(self.manager.balance(), Decimal("14549.50"))

    def test_signed_amount_polymorphism(self):
        self.assertEqual(Income(100, "Зарплата").signed_amount, 100)
        self.assertEqual(Expense(100, "Еда").signed_amount, -100)

    def test_base_class_cannot_be_created(self):
        with self.assertRaises(TypeError):
            Transaction(100, "Еда")

    def test_empty_description_gets_default(self):
        item = self.manager.add("Расход", "10", "Еда", "   ")
        self.assertEqual(item.description, "Без описания")

    def test_totals_by_category_sorted_desc(self):
        self.manager.add("Расход", "100", "Еда")
        self.manager.add("Расход", "900", "Покупки")
        self.manager.add("Расход", "300", "Еда")
        self.assertEqual(self.manager.totals_by_category("Расход"), [("Покупки", Decimal("900")), ("Еда", Decimal("400"))])

    def test_ids_stay_unique_after_delete(self):
        first = self.manager.add("Расход", "10", "Еда")
        second = self.manager.add("Расход", "20", "Еда")
        self.manager.delete(first.transaction_id)
        third = self.manager.add("Расход", "30", "Еда")
        self.assertNotEqual(second.transaction_id, third.transaction_id)


class TestMoneyPrecision(FinanceTestCase):
    def test_amount_is_decimal_with_two_places(self):
        item = self.manager.add("Расход", "0.1", "Еда")
        self.assertIsInstance(item.amount, Decimal)
        self.assertEqual(str(item.amount), "0.10")

    def test_no_float_error_when_adding(self):
        # для float 0.1 + 0.2 = 0.30000000000000004
        self.manager.add("Расход", "0.10", "Еда")
        self.manager.add("Расход", "0.20", "Еда")
        self.assertEqual(self.manager.total_expenses(), Decimal("0.30"))
        self.assertEqual(str(self.manager.total_expenses()), "0.30")

    def test_many_small_operations_exact(self):
        # 1000 операций по 0,10 сом: сумма должна быть ровно 100,00
        for _ in range(1000):
            self.manager.add("Расход", "0.10", "Еда")
        self.assertEqual(self.manager.total_expenses(), Decimal("100.00"))

    def test_balance_with_100000_operations(self):
        operations = []
        expected = Decimal("0.00")
        for i in range(100_000):
            amount = Decimal(i % 997 + 1) / 100 + Decimal("0.07")
            if i % 3:
                operations.append(create_transaction("Расход", amount, "Еда", "x", date(2026, 1, 1)))
                expected -= amount.quantize(Decimal("0.01"))
            else:
                operations.append(create_transaction("Доход", amount, "Зарплата", "x", date(2026, 1, 1)))
                expected += amount.quantize(Decimal("0.01"))
        self.manager.replace_all(operations)
        self.assertEqual(self.manager.count(), 100_000)
        self.assertEqual(self.manager.balance(), expected)
        self.assertEqual(self.manager.total_income() - self.manager.total_expenses(), expected)


class TestValidation(FinanceTestCase):
    def test_invalid_amounts_rejected(self):
        for bad in ["abc", "", "   ", "0", "-5", "nan", "inf", "1e999", "1e999999999", "0,001", "2000000000"]:
            with self.subTest(amount=bad):
                with self.assertRaises(ValidationError):
                    self.manager.add("Расход", bad, "Еда")
        self.assertEqual(self.manager.count(), 0)

    def test_category_must_match_type(self):
        with self.assertRaises(ValidationError):
            self.manager.add("Расход", "100", "Зарплата")
        with self.assertRaises(ValidationError):
            self.manager.add("Доход", "100", "Еда")

    def test_unknown_type_rejected(self):
        with self.assertRaises(ValidationError):
            self.manager.add("Перевод", "100", "Еда")

    def test_future_date_rejected(self):
        tomorrow = (date.today() + timedelta(days=1)).strftime("%d.%m.%Y")
        with self.assertRaises(ValidationError):
            self.manager.add("Расход", "100", "Еда", "", tomorrow)

    def test_bad_date_format_rejected(self):
        for bad in ["31.02.2026", "вчера", "", "2026/10/01"]:
            with self.subTest(date=bad):
                with self.assertRaises(ValidationError):
                    self.manager.add("Расход", "100", "Еда", "", bad)

    def test_too_long_description_rejected(self):
        with self.assertRaises(ValidationError):
            self.manager.add("Расход", "100", "Еда", "а" * 101)


class TestEditDeleteSearch(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.manager.add("Расход", "450", "Еда", "Обед в столовой", "01.10.2026")
        self.manager.add("Расход", "1200", "Транспорт", "Проездной", "03.10.2026")
        self.manager.add("Доход", "15000", "Стипендия", "Стипендия", "05.10.2026")

    def test_search_by_text_case_insensitive(self):
        found = self.manager.search(query="ОБЕД")
        self.assertEqual([t.description for t in found], ["Обед в столовой"])

    def test_search_nothing_found(self):
        self.assertEqual(self.manager.search(query="самолёт"), [])

    def test_filter_by_type_and_category(self):
        self.assertEqual(len(self.manager.search(type_name="Расход")), 2)
        self.assertEqual(len(self.manager.search(category="Стипендия")), 1)
        self.assertEqual(len(self.manager.search(type_name="Доход", category="Еда")), 0)

    def test_sorting(self):
        by_amount = self.manager.search(sort_by="amount", descending=True)
        self.assertEqual([t.amount for t in by_amount], [Decimal("15000"), Decimal("1200"), Decimal("450")])
        by_date = self.manager.search(sort_by="date", descending=False)
        self.assertEqual([t.date_text for t in by_date], ["01.10.2026", "03.10.2026", "05.10.2026"])

    def test_update_changes_record(self):
        target = self.manager.search(query="Проездной")[0]
        self.manager.update(target.transaction_id, "Расход", "1500", "Транспорт", "Проездной", "03.10.2026")
        self.assertEqual(self.manager.get(target.transaction_id).amount, Decimal("1500"))
        self.assertEqual(self.manager.count(), 3)

    def test_update_can_change_type(self):
        target = self.manager.search(query="Обед")[0]
        self.manager.update(target.transaction_id, "Доход", "450", "Подарок", "Вернули долг", "01.10.2026")
        self.assertIsInstance(self.manager.get(target.transaction_id), Income)

    def test_failed_update_keeps_old_data(self):
        target = self.manager.search(query="Проездной")[0]
        with self.assertRaises(ValidationError):
            self.manager.update(target.transaction_id, "Расход", "-1", "Транспорт", "", "03.10.2026")
        self.assertEqual(self.manager.get(target.transaction_id).amount, Decimal("1200"))

    def test_delete_and_delete_missing(self):
        target = self.manager.search(query="Обед")[0]
        self.manager.delete(target.transaction_id)
        self.assertEqual(self.manager.count(), 2)
        with self.assertRaises(LookupError):
            self.manager.delete(target.transaction_id)

    def test_statistics_after_update(self):
        self.manager.add("Расход", "300", "Еда", "Ужин", "02.10.2026")
        self.assertEqual(self.manager.totals_by_category("Расход")[0], ("Транспорт", Decimal("1200")))
        target = self.manager.search(query="Проездной")[0]
        # проездной переносим в категорию «Другое» с меньшей суммой
        self.manager.update(target.transaction_id, "Расход", "100", "Другое", "Проездной", "03.10.2026")
        self.assertEqual(dict(self.manager.totals_by_category("Расход")),
                         {"Еда": Decimal("750"), "Другое": Decimal("100")})
        self.assertEqual(self.manager.total_expenses(), Decimal("850"))
        self.assertEqual(self.manager.balance(), Decimal("14150"))

    def test_statistics_after_delete(self):
        target = self.manager.search(query="Проездной")[0]
        self.manager.delete(target.transaction_id)
        self.assertEqual(self.manager.totals_by_category("Расход"), [("Еда", Decimal("450"))])
        self.assertEqual(self.manager.total_expenses(), Decimal("450"))
        self.assertEqual(self.manager.balance(), Decimal("14550"))


class TestStorage(FinanceTestCase):
    def test_save_and_reload(self):
        self.manager.add("Доход", "32000", "Подработка", "Сайт", "12.10.2026")
        self.manager.add("Расход", "5400", "Покупки", "Клавиатура, чёрная", "18.10.2026")

        new_manager = FinanceManager(CsvStorage(self.path))
        skipped = new_manager.load()
        self.assertEqual(skipped, 0)
        self.assertEqual(new_manager.count(), 2)
        self.assertEqual(new_manager.balance(), Decimal("26600"))
        self.assertEqual(new_manager.search(query="чёрная")[0].description, "Клавиатура, чёрная")

    def test_missing_file_gives_empty_list(self):
        self.assertEqual(self.manager.count(), 0)

    def test_corrupted_rows_are_skipped(self):
        self.path.write_text(
            HEADER +
            "1,Расход,100.00,Еда,Нормальная строка,2026-10-01\n"
            "2,Расход,abc,Еда,Плохая сумма,2026-10-01\n"
            "3,Перевод,100.00,Еда,Плохой тип,2026-10-01\n"
            "4,Расход,100.00,Еда,Плохая дата,не-дата\n"
            "5,Расход\n",
            encoding="utf-8",
        )
        manager = FinanceManager(CsvStorage(self.path))
        skipped = manager.load()
        self.assertEqual(skipped, 4)
        self.assertEqual(manager.count(), 1)
        self.assertEqual(len(manager.storage.skipped_details), 4)

    def test_corrupted_rows_survive_in_backup(self):
        original = (HEADER + "1,Расход,100.00,Еда,Ок,2026-10-01\n"
                    "2,Расход,abc,Еда,ВАЖНАЯ ЗАПИСЬ,2026-10-02\n")
        self.path.write_text(original, encoding="utf-8")
        manager = FinanceManager(CsvStorage(self.path))
        manager.load()
        manager.add("Расход", "5", "Еда", "новая")  # перезапись файла
        self.assertNotIn("ВАЖНАЯ ЗАПИСЬ", self.path.read_text(encoding="utf-8-sig"))
        backups = [p.read_text(encoding="utf-8") for p in manager.storage.list_backups()]
        self.assertTrue(any("ВАЖНАЯ ЗАПИСЬ" in text for text in backups))

    def test_backup_created_before_overwriting(self):
        self.manager.add("Расход", "10", "Еда", "первая")
        self.manager.add("Расход", "20", "Еда", "вторая")
        manager = self.new_manager()
        manager.add("Расход", "30", "Еда", "третья")  # в новой сессии - новая копия
        copies = manager.storage.list_backups()
        self.assertGreaterEqual(len(copies), 1)
        self.assertTrue(any("вторая" in p.read_text(encoding="utf-8-sig") for p in copies))

    def test_backup_rotation(self):
        storage = CsvStorage(self.path, max_backups=3)
        manager = FinanceManager(storage)
        manager.load()
        manager.add("Расход", "10", "Еда")
        for i in range(7):
            storage.backup("тест{}".format(i))
        self.assertEqual(len(storage.list_backups()), 3)

    def test_duplicate_ids_are_repaired(self):
        self.path.write_text(
            HEADER +
            "1,Расход,100.00,Еда,Первая,2026-10-01\n"
            "1,Расход,200.00,Еда,Вторая,2026-10-02\n",
            encoding="utf-8",
        )
        manager = FinanceManager(CsvStorage(self.path))
        manager.load()
        ids = [t.transaction_id for t in manager.transactions]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(manager.count(), 2)  # обе записи сохранены
        self.assertEqual(manager.repaired_ids, 1)
        self.assertEqual(manager.total_expenses(), Decimal("300"))

    def test_save_error_rolls_back(self):
        class BrokenStorage(BaseStorage):
            def load(self):
                return []

            def save(self, transactions):
                raise StorageError("диск недоступен")

        manager = FinanceManager(BrokenStorage())
        manager.load()
        with self.assertRaises(StorageError):
            manager.add("Расход", "100", "Еда")
        self.assertEqual(manager.count(), 0)

    def test_demo_file_is_valid(self):
        storage = CsvStorage(DEMO_FILE)
        items = storage.load()
        self.assertEqual(storage.skipped_rows, 0)
        self.assertGreaterEqual(len(items), 20)


class TestIdentifiers(FinanceTestCase):
    def test_id_not_reused_after_deleting_last(self):
        first = self.manager.add("Расход", "10", "Еда")
        last = self.manager.add("Расход", "20", "Еда")
        self.manager.delete(last.transaction_id)
        new = self.manager.add("Расход", "30", "Еда")
        self.assertGreater(new.transaction_id, last.transaction_id)
        self.assertNotEqual(new.transaction_id, first.transaction_id)

    def test_id_counter_survives_restart(self):
        self.manager.add("Расход", "10", "Еда")
        last = self.manager.add("Расход", "20", "Еда")
        self.manager.delete(last.transaction_id)
        manager = self.new_manager()
        new = manager.add("Расход", "30", "Еда")
        self.assertGreater(new.transaction_id, last.transaction_id)

    def test_id_counter_survives_clear(self):
        self.manager.add("Расход", "10", "Еда")
        last = self.manager.add("Расход", "20", "Еда")
        self.manager.clear()
        new = self.new_manager().add("Расход", "30", "Еда")
        self.assertGreater(new.transaction_id, last.transaction_id)

    def test_missing_id_column_gets_new_ids(self):
        self.path.write_text(
            "type,amount,category,description,date\n"
            "Расход,100.00,Еда,Без номера,2026-10-01\n"
            "Расход,50.00,Еда,Тоже без номера,2026-10-02\n",
            encoding="utf-8",
        )
        manager = self.new_manager()
        self.assertEqual(sorted(t.transaction_id for t in manager.transactions), [1, 2])


class TestExcelAndFileProblems(FinanceTestCase):
    def test_semicolon_csv_from_russian_excel(self):
        self.path.write_text(
            "id;type;amount;category;description;date\n"
            "1;Расход;100,50;Еда;Обед;06.10.2026\n"
            "2;Доход;15000;Стипендия;Стипендия;05.10.2026\n",
            encoding="utf-8-sig",
        )
        manager = self.new_manager()
        self.assertEqual(manager.count(), 2)
        self.assertEqual(manager.balance(), Decimal("14899.50"))

    def test_windows_1251_encoding(self):
        self.path.write_bytes((HEADER + "1,Расход,100.00,Еда,Обед,2026-10-01\n").encode("cp1251"))
        manager = self.new_manager()
        self.assertEqual(manager.count(), 1)
        self.assertEqual(manager.transactions[0].description, "Обед")

    def test_reordered_columns_and_extra_column(self):
        self.path.write_text(
            "date,amount,type,category,description,id,comment\n"
            "2026-10-01,100.00,Расход,Еда,Обед,7,лишний столбец\n",
            encoding="utf-8",
        )
        manager = self.new_manager()
        self.assertEqual(manager.count(), 1)
        self.assertEqual(manager.transactions[0].transaction_id, 7)

    def test_missing_required_column_blocks_overwriting(self):
        original = "id,type,category,description,date\n1,Расход,Еда,Нет суммы,2026-10-01\n"
        self.path.write_text(original, encoding="utf-8")
        manager = FinanceManager(CsvStorage(self.path))
        with self.assertRaises(StorageError):
            manager.load()
        with self.assertRaises(StorageError):  # новая запись не должна затереть чужой файл
            manager.add("Расход", "10", "Еда", "новая")
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_reload_after_fixing_file(self):
        self.path.write_text("id,type,category,description,date\n1,Расход,Еда,x,2026-10-01\n", encoding="utf-8")
        manager = FinanceManager(CsvStorage(self.path))
        with self.assertRaises(StorageError):
            manager.load()
        self.path.write_text(HEADER + "1,Расход,10.00,Еда,x,2026-10-01\n", encoding="utf-8")
        manager.load()
        manager.add("Расход", "5", "Еда", "после исправления")
        self.assertEqual(manager.count(), 2)

    def test_file_changed_by_another_program(self):
        self.manager.add("Расход", "10", "Еда", "моя")
        other = self.new_manager()  # «вторая копия программы»
        other.add("Расход", "99", "Еда", "чужая")
        with self.assertRaises(StorageConflictError):
            self.manager.add("Расход", "20", "Еда", "ещё одна")
        self.assertEqual(self.manager.count(), 1)  # состояние в памяти не изменилось
        self.manager.load()  # перезагрузка
        self.manager.add("Расход", "20", "Еда", "ещё одна")
        self.assertEqual(self.manager.count(), 3)

    def test_write_permission_error(self):
        with mock.patch.object(storage_module.os, "replace", side_effect=PermissionError("отказано")):
            with self.assertRaises(StorageError) as context:
                self.manager.add("Расход", "10", "Еда")
        self.assertIn("Нет прав на запись", str(context.exception))
        self.assertEqual(self.manager.count(), 0)

    def test_check_writable_reports_problem(self):
        self.assertIsNone(self.manager.storage.check_writable())
        with mock.patch.object(storage_module.os, "access", return_value=False):
            self.assertIn("Нет прав на запись", self.manager.storage.check_writable())

    def test_write_error_keeps_old_file(self):
        self.manager.add("Расход", "10", "Еда", "старая")
        before = self.path.read_text(encoding="utf-8-sig")
        with mock.patch.object(storage_module.os, "replace", side_effect=OSError("диск полон")):
            with self.assertRaises(StorageError):
                self.manager.add("Расход", "20", "Еда", "новая")
        self.assertEqual(self.path.read_text(encoding="utf-8-sig"), before)


class TestInstanceLock(FinanceTestCase):
    def test_second_instance_is_refused(self):
        first = InstanceLock(Path(self.tmp.name) / "x.lock")
        first.acquire()
        self.addCleanup(first.release)
        # блокировку «чужого» процесса имитируем PID родительского процесса
        with mock.patch.object(storage_module.os, "getpid", return_value=os.getppid() or 1):
            second = InstanceLock(Path(self.tmp.name) / "x.lock")
            with self.assertRaises(AlreadyRunningError):
                second.acquire()

    def test_lock_released_and_reacquired(self):
        lock = InstanceLock(Path(self.tmp.name) / "y.lock")
        lock.acquire()
        lock.release()
        again = InstanceLock(Path(self.tmp.name) / "y.lock")
        again.acquire()
        again.release()

    def test_stale_lock_is_taken_over(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()  # процесс завершён, его номер больше не занят
        path = Path(self.tmp.name) / "z.lock"
        path.write_text(str(process.pid), encoding="utf-8")
        lock = InstanceLock(path)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertEqual(path.read_text(encoding="utf-8"), str(os.getpid()))


class TestDemoAndTrash(FinanceTestCase):
    def test_demo_does_not_destroy_real_data(self):
        self.manager.add("Доход", "50000", "Зарплата", "Моя реальная зарплата", "01.10.2026")
        self.manager.replace_all(CsvStorage(DEMO_FILE).load())
        self.assertFalse(any("реальная" in t.description for t in self.manager.transactions))
        # реальные данные в корзине и в резервной копии
        self.assertTrue(any("реальная" in t.description for t, _ in self.manager.deleted))
        self.assertTrue(any("реальная" in p.read_text(encoding="utf-8-sig") for p in self.manager.storage.list_backups()))
        # и их можно вернуть
        self.manager.restore_all()
        self.assertTrue(any("реальная" in t.description for t in self.manager.transactions))
        ids = [t.transaction_id for t in self.manager.transactions]
        self.assertEqual(len(ids), len(set(ids)))

    def test_clear_goes_to_trash(self):
        self.manager.add("Расход", "10", "Еда", "а")
        self.manager.add("Расход", "20", "Еда", "б")
        self.manager.clear()
        self.assertEqual(self.manager.count(), 0)
        self.assertEqual(len(self.manager.deleted), 2)
        self.assertEqual(self.manager.restore_all(), 2)
        self.assertEqual(self.manager.count(), 2)

    def test_replace_all_and_clear_saved_to_file(self):
        items = CsvStorage(DEMO_FILE).load()
        self.manager.replace_all(items)
        self.assertEqual(self.manager.count(), len(items))
        self.manager.clear()
        self.assertEqual(self.manager.count(), 0)
        self.assertEqual(FinanceManager(CsvStorage(self.path)).load(), 0)
        self.assertEqual(self.new_manager().count(), 0)

    def test_restore_deleted_operation(self):
        item = self.manager.add("Расход", "450", "Еда", "Обед")
        self.manager.delete(item.transaction_id)
        self.assertEqual(self.manager.count(), 0)
        self.assertEqual(len(self.manager.deleted), 1)
        restored = self.manager.restore(item.transaction_id)
        self.assertEqual(restored.transaction_id, item.transaction_id)
        self.assertEqual(self.manager.count(), 1)
        self.assertEqual(self.manager.deleted, [])
        self.assertEqual(self.manager.total_expenses(), Decimal("450"))

    def test_trash_survives_restart(self):
        item = self.manager.add("Расход", "450", "Еда", "Обед")
        self.manager.delete(item.transaction_id)
        manager = self.new_manager()
        self.assertEqual(len(manager.deleted), 1)
        manager.restore(item.transaction_id)
        self.assertEqual(self.new_manager().count(), 1)

    def test_restore_missing_raises(self):
        with self.assertRaises(LookupError):
            self.manager.restore(12345)

    def test_trash_size_is_limited(self):
        with mock.patch.object(manager_module, "MAX_DELETED", 3):
            for i in range(6):
                item = self.manager.add("Расход", str(i + 1), "Еда", "п{}".format(i))
                self.manager.delete(item.transaction_id)
        self.assertEqual(len(self.manager.deleted), 3)

    def test_purge_trash(self):
        item = self.manager.add("Расход", "10", "Еда")
        self.manager.delete(item.transaction_id)
        self.manager.purge_deleted()
        self.assertEqual(self.new_manager().deleted, [])

    def test_failed_delete_does_not_change_trash(self):
        item = self.manager.add("Расход", "10", "Еда")
        with mock.patch.object(storage_module.os, "replace", side_effect=OSError("сбой")):
            with self.assertRaises(StorageError):
                self.manager.delete(item.transaction_id)
        self.assertEqual(self.manager.count(), 1)
        self.assertEqual(self.manager.deleted, [])


class TestFormulaProtection(FinanceTestCase):
    def test_escape_helpers_round_trip(self):
        for text in ["=1+1", "+7", "-5 сом", "@cmd", "'=x", "''x", "'abc", "обычный текст", "", "a=b"]:
            with self.subTest(text=text):
                self.assertEqual(unescape_cell(escape_cell(text)), text)

    def test_formula_in_description_is_neutralized_in_file(self):
        for text in ["=HYPERLINK(\"http://x\",\"клик\")", "+1", "-1", "@SUM(A1)"]:
            self.manager.add("Расход", "1", "Еда", text)
        content = self.path.read_text(encoding="utf-8-sig").splitlines()[1:]
        for line in content:
            description = line.split(",", 4)[4]
            self.assertTrue(description.lstrip('"').startswith("'"), line)

    def test_formula_description_round_trip(self):
        original = ["=1+1", "-5 сом за проезд", "'=уже с апострофом"]
        for text in original:
            self.manager.add("Расход", "1", "Еда", text)
        manager = self.new_manager()
        self.assertEqual(sorted(t.description for t in manager.transactions), sorted(original))


if __name__ == "__main__":
    unittest.main(verbosity=2)
