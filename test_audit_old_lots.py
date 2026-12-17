# -*- coding: utf-8 -*-
"""Аудит старых лотов (scripts/audit_old_lots.py): только читает, считает
возраст выдачи, старые лоты и заполненность карточек. 16.12.2026."""
import datetime
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "scripts"))

import audit_old_lots
import db_schema

NOW = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc)


def iso(days_ago):
    return (NOW - datetime.timedelta(days=days_ago)).isoformat()


def lot(number, **fields):
    row = {"url": "https://example.org/%d" % number, "city": "Одинцово",
           "price": 5_000_000 + number, "source": "yandex", "verdict": 1,
           "detected_at": iso(3), "last_seen": iso(1), "phone": None,
           "address": None, "address_norm": None, "photo_url": None,
           "build_year": None}
    row.update(fields)
    return row


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit_old_")
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        rows = [
            lot(1, detected_at=iso(0.2), last_seen=iso(0.1),
                address="ул. Мира, 1", address_norm="мира 1",
                photo_url="https://example.org/1.jpg", build_year=1990),
            lot(2, detected_at=iso(1.5), last_seen=iso(2.5), phone="+79000000002"),
            lot(3, detected_at=iso(4), last_seen=iso(9), city="Химки"),
            lot(4, detected_at=iso(40), last_seen=iso(40), address_norm=""),
            lot(5, detected_at=None, last_seen=None, address="ул. Мира, 1",
                address_norm="Мира 1"),
            lot(6, detected_at=iso(50), last_seen=iso(50)),
            # не выдача: агент и собственник без цены
            lot(7, verdict=2), lot(8, price=None),
        ]
        columns = list(rows[0])
        conn.executemany(
            "INSERT INTO listings (%s) VALUES (%s)"
            % (", ".join(columns), ", ".join("?" * len(columns))),
            [tuple(row[name] for name in columns) for row in rows])
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_counts(self):
        result = audit_old_lots.audit(self.db, now=NOW)
        self.assertEqual((result["visible"], result["listings_in_db"]), (6, 8))
        self.assertEqual(result["by_source"], {"yandex": 6})
        self.assertEqual(result["by_age"], {
            "до 24 ч": 1, "24–48 ч": 1, "2–7 суток": 1, "7–30 суток": 0,
            "старше 30 суток": 2, "без даты": 1})
        self.assertEqual(result["by_last_seen"], {
            "до 48 ч": 1, "2–7 суток": 1, "старше 7 суток": 3, "без даты": 1})
        # старые: не встречены больше 7 суток (лоты 3, 4, 6) или даты нет
        # (лот 5 — жив ли лот, неизвестно); телефона у старых здесь нет
        self.assertEqual((result["stale"], result["stale_with_phone"]), (4, 0))
        self.assertEqual(result["stale_by_city"], [("Одинцово", 3), ("Химки", 1)])

    def test_filled_counts_only_real_values(self):
        # 16.12.2026: пустые поля считались заполненными — счётчик рос всегда
        result = audit_old_lots.audit(self.db, now=NOW)
        self.assertEqual(result["filled"]["цена"], 6)
        self.assertEqual(result["filled"]["год дома"], 1)
        self.assertEqual(result["filled"]["фото"], 1)
        self.assertEqual(result["filled"]["кухня"], 0)
        self.assertEqual(result["filled"]["потолки"], 0)
        # без адреса и без фото: лоты 2, 3, 4 (пустой адрес) и 6
        self.assertEqual(result["bare"], 4)
        self.assertEqual((result["address_dupe_groups"],
                          result["address_dupe_lots"]), (1, 2))

    def test_city_filter_and_text_report(self):
        result = audit_old_lots.audit(self.db, city="Химки", now=NOW)
        self.assertEqual(result["visible"], 1)
        text = audit_old_lots.format_report(result)
        self.assertIn("Выдача (собственники с ценой, Химки): 1 лотов", text)
        self.assertRegex(text, r"до 24 ч\s+0 \(0\.0 %\)")
        self.assertIn("100 %", audit_old_lots.format_report(
            audit_old_lots.audit(self.db, city="Одинцово", now=NOW)))
        self.assertEqual(audit_old_lots.format_report(
            audit_old_lots.audit(self.db, city="Нет такого", now=NOW)),
            "Выдача (собственники с ценой, Нет такого): 0 лотов, в базе всего 8")

    def test_share_does_not_round_to_hundred(self):
        self.assertEqual(audit_old_lots._share(5, 5), "100 %")
        self.assertEqual(audit_old_lots._share(3841, 3849), "3841 (99.8 %)")
        self.assertEqual(audit_old_lots._share(9999, 10000), "9999 (99.99 %)")
        self.assertEqual(audit_old_lots._share(1, 3), "1 (33.3 %)")
        self.assertEqual(audit_old_lots._share(0, 0), "0")

    def test_report_and_database_untouched(self):
        # библиотека без разбора аргументов: отчёт — по базе в корне или той,
        # что передана функции (17.12.2026: шлюз не принимал --db/--city)
        before = pathlib.Path(self.db).read_bytes()
        text = audit_old_lots.report(self.db)
        self.assertIn("Выдача (собственники с ценой): 6 лотов", text)
        missing = os.path.join(self.tmp, "no.db")
        with self.assertRaises(sqlite3.OperationalError):
            audit_old_lots.audit(missing)
        self.assertFalse(os.path.exists(missing))       # пустую базу не создал
        self.assertEqual(pathlib.Path(self.db).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
