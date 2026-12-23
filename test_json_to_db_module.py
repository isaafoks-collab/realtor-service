# -*- coding: utf-8 -*-
"""json_to_db как модуль: импорт ничего не читает и не пишет (задача C, 03.12.2026).

Конвертер был скриптом «на уровне модуля»: `import json_to_db` в предполётной
проверке читал data/listings.json и переписывал listings.db в текущем каталоге,
а на чистом клоне без данных падал. Запуск:
    python -m unittest test_json_to_db_module
"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import json_to_db


class ImportCase(unittest.TestCase):
    def test_import_in_empty_dir_touches_nothing(self):
        # Чистый клон: нет ни data/listings.json, ни базы — импорт молчит и
        # ничего не создаёт.
        tmp = tempfile.mkdtemp(prefix="j2db_import_")
        try:
            proc = subprocess.run(
                [sys.executable, "-c", "import json_to_db; print('import-ok')"],
                cwd=tmp, env=dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1"),
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "import-ok")
            self.assertEqual(os.listdir(tmp), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class LoadStoreCase(unittest.TestCase):
    def test_wrapped_and_bare_formats(self):
        tmp = tempfile.mkdtemp(prefix="j2db_store_")
        try:
            wrapped = os.path.join(tmp, "wrapped.json")
            with pathlib.Path(wrapped).open("w", encoding="utf-8") as handle:
                json.dump({"listings": {"1": {"url": "https://a/1"}},
                           "owners": ["1", "1"]}, handle)
            bare = os.path.join(tmp, "bare.json")
            with pathlib.Path(bare).open("w", encoding="utf-8") as handle:
                json.dump({"2": {"url": "https://a/2"}}, handle)
            listings, owners = json_to_db.load_store(wrapped)
            self.assertEqual(list(listings), ["1"])
            self.assertEqual(owners, {"1"})
            listings, owners = json_to_db.load_store(bare)
            self.assertEqual(list(listings), ["2"])
            self.assertEqual(owners, set())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MainCase(unittest.TestCase):
    def test_main_converts_store_and_reports(self):
        tmp = tempfile.mkdtemp(prefix="j2db_main_")
        try:
            store = os.path.join(tmp, "store.json")
            with pathlib.Path(store).open("w", encoding="utf-8") as handle:
                json.dump({"listings": {
                    "111": {"city": "Саратов", "price": 4500000, "rooms": 2,
                            "raw": {"totalArea": 38.5, "isByHomeowner": True}},
                    "222": {"city": "Саратов", "price": 3000000},
                }, "owners": ["111", "222"]}, handle, ensure_ascii=False)
            db = os.path.join(tmp, "l.db")
            out = io.StringIO()
            saved = (json_to_db.STORE_PATH, json_to_db.DB_PATH)
            json_to_db.STORE_PATH, json_to_db.DB_PATH = store, db
            try:
                with contextlib.redirect_stdout(out):
                    stats = json_to_db.main()
            finally:
                json_to_db.STORE_PATH, json_to_db.DB_PATH = saved
            self.assertIn("owners в json: 2", out.getvalue())
            self.assertIn("ИТОГ: новых=2, обновлено=0, всего=2", out.getvalue())
            self.assertEqual((stats["new"], stats["total"]), (2, 2))
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*), SUM(is_owner) FROM listings").fetchone(),
                    (2, 2))
            finally:
                conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class SchemaCase(unittest.TestCase):
    """База (блок «Диск и быстрые победы», 23.12.2026): WAL + synchronous=NORMAL
    и индекс по published_at ставятся схемой — на каждом соединении писателя."""

    def test_ensure_sets_wal_normal_and_published_index(self):
        tmp = tempfile.mkdtemp(prefix="j2db_schema_")
        try:
            db = os.path.join(tmp, "l.db")
            conn = sqlite3.connect(db)
            try:
                # новое соединение: SQLite по умолчанию synchronous=FULL (2)
                self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
                db_schema.ensure(conn)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)
                indexes = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name='listings'")}
                self.assertIn("idx_listings_published_at", indexes)
                # повтор и второе соединение: идемпотентно, без ошибок
                db_schema.ensure(conn)
                other = sqlite3.connect(db)
                try:
                    db_schema.ensure(other)
                    self.assertEqual(other.execute("PRAGMA synchronous").fetchone()[0], 1)
                finally:
                    other.close()
            finally:
                conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
