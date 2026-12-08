"""Точка входа: запуск приложения «Менеджер личных финансов»."""

import tkinter as tk
from tkinter import messagebox

from app import DATA_FILE, FinanceApp
from storage import CsvStorage, StorageError


def main():
    root = tk.Tk()
    lock = CsvStorage(DATA_FILE).make_lock()
    try:
        lock.acquire()  # второй экземпляр программы с тем же файлом данных не запускается
    except StorageError as error:
        root.withdraw()
        messagebox.showerror("Менеджер личных финансов", str(error))
        root.destroy()
        return
    try:
        FinanceApp(root)
        root.mainloop()
    finally:
        lock.release()


if __name__ == "__main__":
    main()
