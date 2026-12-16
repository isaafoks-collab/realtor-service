# -*- coding: utf-8 -*-
"""db_backup: WAL-безопасный бэкап и restore-проверка.
Запуск: python -m unittest test_db_backup"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db_backup


def make_src(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE listings "
                 "(rowid_ INTEGER PRIMARY KEY, city TEXT, price REAL)")
    conn.executemany("INSERT INTO listings (city, price) VALUES (?,?)",
                     [("Одинцово", 7_200_000), ("Саратов", 3_500_000)])
    conn.commit()
    conn.close()


class DbBackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "listings.db")
        self.dst = os.path.join(self.tmp.name, "backup.sqlite")
        make_src(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def test_backup_via_backup_api_preserves_last_row(self):
        db_backup.backup(self.src, self.dst)
        self.assertTrue(db_backup.verify(self.src, self.dst))

    def test_verify_detects_corrupted_backup(self):
        db_backup.backup(self.src, self.dst)
        conn = sqlite3.connect(self.dst)
        conn.execute("DELETE FROM listings WHERE rowid=(SELECT MAX(rowid) FROM listings)")
        conn.commit()
        conn.close()
        self.assertFalse(db_backup.verify(self.src, self.dst))

    def test_verify_detects_missing_table(self):
        conn = sqlite3.connect(self.dst)
        conn.execute("CREATE TABLE other (x)")
        conn.close()
        self.assertFalse(db_backup.verify(self.src, self.dst))

    def test_cli_exit_codes(self):
        self.assertEqual(db_backup.main(["db_backup.py", self.src, self.dst]), 0)

    def test_cli_passes_when_pipeline_wrote_between_copy_and_check(self):
        # 11.12.2026: утренний прогон скопировал базу, конвейер записал в неё
        # новый лот, проверка сравнила копию с уже изменившейся базой — и
        # целая копия удалена («копия базы не создалась»). Проверять надо
        # копию и снимок, с которого она сделана.
        real = {name: getattr(db_backup, name) for name in ("verify", "_verify")
                if hasattr(db_backup, name)}

        def write_then_check(name):
            def wrapped(*args):
                writer = sqlite3.connect(self.src)
                writer.execute("INSERT INTO listings (city, price) VALUES ('Казань', 1)")
                writer.commit()
                writer.close()
                return real[name](*args)
            return wrapped

        for name in real:
            setattr(db_backup, name, write_then_check(name))
        try:
            self.assertEqual(db_backup.main(["db_backup.py", self.src, self.dst]), 0)
        finally:
            for name, value in real.items():
                setattr(db_backup, name, value)

    def test_cli_passes_when_pipeline_writes_during_copy(self):
        # как на VPS: конвейер пишет в базу всё время, пока идёт копия
        conn = sqlite3.connect(self.src)
        conn.executemany("INSERT INTO listings (city, price) VALUES (?,?)",
                         [("Казань", i) for i in range(20000)])
        conn.commit()
        conn.close()
        stop = threading.Event()

        def writer():
            own = sqlite3.connect(self.src, timeout=30)
            n = 0
            while not stop.is_set():
                own.execute("INSERT INTO listings (city, price) VALUES ('Казань', ?)", (n,))
                own.commit()
                n += 1
                time.sleep(0.001)
            own.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            rc = db_backup.main(["db_backup.py", self.src, self.dst])
        finally:
            stop.set()
            thread.join(timeout=30)
        self.assertEqual(rc, 0)
        copy = sqlite3.connect(self.dst)
        self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        copy.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
