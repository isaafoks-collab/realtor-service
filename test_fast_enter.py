# -*- coding: utf-8 -*-
"""Быстрый вход горячего города (24.12.2026, блок «Скорость»).

Новый лот Одинцово пишется в базу сразу после опроса ЦИАН, а не после
полной конвертации в конце цикла. Пишутся только новые записи, статистика
классификатора — по всему буферу: вердикт нового лота тот же, что даст
полная конвертация, а чужие строки она не трогает. Всё офлайн, база во
временном каталоге.

Запуск: python -m unittest test_fast_enter"""
import contextlib
import io
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import db_schema
import json_to_db
import owner_classifier
import runner

PHONE = "+79991234567"
AUTHOR = {"cianUserId": 77001}


def rec(oid, author=AUTHOR, phone=PHONE, price=5_000_000):
    """Оффер ЦИАН: собственник по флагу площадки; автор и телефон задаются —
    от них зависит статистика классификатора (author_group, phone_shared)."""
    return {"city": "Одинцово", "phone": phone,
            "raw": {"id": oid, "user": author, "isByHomeowner": True,
                    "bargainTerms": {"price": price}}}


def url_of(oid):
    return "https://www.cian.ru/sale/flat/%d/" % oid


def store(count, start=1, **kwargs):
    return {str(start + index): rec(start + index, **kwargs) for index in range(count)}


def quiet(conn, listings, owners, focus=None):
    with contextlib.redirect_stdout(io.StringIO()):
        return json_to_db.convert(conn, listings, owners, focus=focus)


def verdicts(conn, skip=None):
    sql = "SELECT url, verdict, verdict_rules FROM listings"
    args = ()
    if skip:
        sql += " WHERE url <> ?"
        args = (skip,)
    return {row[0]: (row[1], row[2])
            for row in conn.execute(sql + " ORDER BY url", args)}


class Spy(sqlite3.Connection):
    """Соединение, запоминающее свои запросы (проверка «не обходит таблицу»)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.statements = []

    def execute(self, sql, *args, **kwargs):
        self.statements.append(sql)
        return super().execute(sql, *args, **kwargs)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fast_enter_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = os.path.join(self.tmp, "listings.db")

    def connect(self, path=None, factory=None):
        conn = sqlite3.connect(path or self.db, factory=factory) if factory else \
            sqlite3.connect(path or self.db)
        db_schema.ensure(conn)
        self.addCleanup(conn.close)
        return conn


class TestScopedVerdicts(Base):
    """owner_classifier.run(only_urls=…): пересчёт выбранных строк."""

    def test_only_named_rows_are_recomputed(self):
        conn = self.connect()
        quiet(conn, store(4), ["1", "2", "3", "4"])
        before = verdicts(conn)
        stats = owner_classifier.run(conn, store(4), apply=True, only_urls=[url_of(2)])
        self.assertEqual((stats["total"], stats["updated"]), (1, 0))
        self.assertEqual(verdicts(conn), before)

    def test_empty_list_touches_nothing(self):
        conn = self.connect()
        quiet(conn, store(3), ["1", "2", "3"])
        before = verdicts(conn)
        stats = owner_classifier.run(conn, store(3), apply=True, only_urls=[])
        self.assertEqual(stats["total"], 0)
        self.assertEqual(verdicts(conn), before)

    def test_unknown_url_is_no_rows(self):
        conn = self.connect()
        stats = owner_classifier.run(conn, {}, apply=True,
                                     only_urls=["https://example.invalid/none"])
        self.assertEqual(stats["total"], 0)

    def test_stats_of_authors_and_phones_come_from_the_whole_store(self):
        # автор с пятью лотами и телефон при трёх и более — два мягких сигнала,
        # лот уходит в агенты; статистика — по всему буферу, не по новым записям
        conn = self.connect()
        quiet(conn, store(4), ["1", "2", "3", "4"])
        new = {"50": rec(50)}
        quiet(conn, new, ["50"], focus=new)          # без статистики — собственник
        self.assertEqual(verdicts(conn)[url_of(50)][0], 1)
        stats = owner_classifier.run(conn, dict(store(4), **new), apply=True,
                                     only_urls=[url_of(50)])
        self.assertEqual((stats["total"], stats["verdicts"][2]), (1, 1))
        verdict, rules = verdicts(conn)[url_of(50)]
        self.assertEqual(verdict, 2)
        self.assertIn("author_group", rules)
        self.assertIn("phone_shared", rules)

    def test_scoped_run_reads_raw_offers_of_named_lots_only(self):
        conn = self.connect(factory=Spy)
        quiet(conn, store(2), ["1", "2"])
        conn.statements.clear()
        owner_classifier.run(conn, store(2), apply=False,
                             only_urls=[url_of(1), url_of(2)])
        joins = [sql for sql in conn.statements
                 if "listing_sources" in sql and "raw_listings" in sql]
        self.assertEqual(len(joins), 1)
        self.assertIn("WHERE ls.listing_id IN (?,?)", " ".join(joins[0].split()))


class TestConvertFocus(Base):
    """convert(focus=…): новые лоты пишутся, чужие строки не пересчитываются."""

    FULL = dict(store(4), **{"50": rec(50)})
    OWNERS = ["1", "2", "3", "4", "50"]

    def test_new_lot_gets_the_verdict_of_a_full_conversion(self):
        first = self.connect()
        quiet(first, store(4), ["1", "2", "3", "4"])
        quiet(first, self.FULL, self.OWNERS, focus={"50": rec(50)})
        # сверка: та же база, собранная полным прогоном
        reference = self.connect(os.path.join(self.tmp, "full.db"))
        quiet(reference, self.FULL, self.OWNERS)
        self.assertEqual(verdicts(first)[url_of(50)], verdicts(reference)[url_of(50)])

    def test_untouched_rows_keep_verdict_and_detection_time(self):
        conn = self.connect()
        quiet(conn, store(4), ["1", "2", "3", "4"])
        before = {row[0]: tuple(row[1:]) for row in conn.execute(
            "SELECT url, verdict, verdict_rules, detected_at FROM listings")}
        quiet(conn, self.FULL, self.OWNERS, focus={"50": rec(50)})
        after = {row[0]: tuple(row[1:]) for row in conn.execute(
            "SELECT url, verdict, verdict_rules, detected_at FROM listings WHERE url <> ?",
            (url_of(50),))}
        self.assertEqual(after, before)
        detected = conn.execute("SELECT detected_at FROM listings WHERE url=?",
                                (url_of(50),)).fetchone()[0]
        self.assertTrue(detected)

    def test_full_conversion_after_focus_keeps_the_lot_and_counts_nothing_new(self):
        # полная конвертация в конце цикла — сверка: лот уже в базе, время
        # обнаружения и вердикт сохраняются
        conn = self.connect()
        quiet(conn, store(4), ["1", "2", "3", "4"])
        quiet(conn, self.FULL, self.OWNERS, focus={"50": rec(50)})
        lot = verdicts(conn, skip=url_of(50))
        detected = conn.execute("SELECT detected_at FROM listings WHERE url=?",
                                (url_of(50),)).fetchone()[0]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            summary = json_to_db.convert(conn, self.FULL, self.OWNERS)
        self.assertEqual(summary["new"], 0)
        self.assertEqual(conn.execute("SELECT detected_at FROM listings WHERE url=?",
                                      (url_of(50),)).fetchone()[0], detected)
        self.assertIn("ИТОГ:", out.getvalue())
        self.assertEqual(len(lot), 4)                 # прочие строки — дело сверки

    def test_focus_skips_the_whole_table_summary(self):
        conn = self.connect(factory=Spy)
        quiet(conn, {"1": rec(1)}, ["1"], focus={"1": rec(1)})
        heavy = [sql for sql in conn.statements
                 if "COUNT(*) FROM listings" in sql and " WHERE " not in sql]
        self.assertEqual(heavy, [])

    def test_focus_returns_no_table_totals(self):
        conn = self.connect()
        summary = quiet(conn, {"1": rec(1)}, ["1"], focus={"1": rec(1)})
        self.assertEqual((summary["new"], summary["total"], summary["owners"]),
                         (1, None, None))


class TestPhoneIndex(Base):
    def test_ensure_creates_index_and_counter_uses_it(self):
        # «сколько лотов с этим номером» — по индексу, а не по обходу таблицы:
        # быстрый вход считает это в каждом цикле
        conn = self.connect()
        names = {row[1] for row in conn.execute("PRAGMA index_list(listings)")}
        self.assertIn("idx_listings_phone", names)
        plan = " ".join(row[3] for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT phone, COUNT(*) FROM listings "
            "WHERE phone IS NOT NULL AND phone <> '' GROUP BY phone"))
        self.assertIn("idx_listings_phone", plan)


class TestFastEnter(Base):
    """Настоящий fast_enter: набор тестов запускают с REALTOR_FAST_ENTER=0,
    чтобы случайный вызов не тронул базу в каталоге проекта, — здесь
    выключатель снимаем."""

    FRESH = {"50": rec(50, author={"cianUserId": 999}, phone="+79990000001")}

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("REALTOR_FAST_ENTER", None)

    def data(self, listings):
        return {"listings": listings, "owners": list(listings)}

    def test_nothing_new_touches_no_database(self):
        root = os.path.join(self.tmp, "root")
        os.makedirs(root)
        self.assertEqual(runner.fast_enter(root, self.data({}), {}), (0, 0.0))
        self.assertEqual(os.listdir(root), [])

    def test_switch_off(self):
        root = os.path.join(self.tmp, "off")
        os.makedirs(root)
        with mock.patch.dict(os.environ, {"REALTOR_FAST_ENTER": "0"}):
            entered = runner.fast_enter(root, self.data(self.FRESH), self.FRESH)
        self.assertEqual(entered, (0, 0.0))
        self.assertEqual(os.listdir(root), [])

    def test_fresh_lot_is_written_with_its_verdict(self):
        self.connect()                       # база на месте, как на сервере
        out = io.StringIO()
        data = self.data(dict(store(4), **self.FRESH))
        with contextlib.redirect_stdout(out):
            entered, spent = runner.fast_enter(self.tmp, data, self.FRESH)
        self.assertEqual(entered, 1)
        self.assertLess(spent, 30.0)
        self.assertEqual(out.getvalue(), "")  # сводка конвертера — не в журнал конвейера
        conn = sqlite3.connect(self.db)
        row = conn.execute("SELECT verdict, detected_at, city, price FROM listings "
                           "WHERE url=?", (url_of(50),)).fetchone()
        conn.close()
        self.assertEqual((row[0], row[2], row[3]), (1, "Одинцово", 5_000_000.0))
        self.assertTrue(row[1])

    def test_error_is_logged_and_not_raised(self):
        logs = []
        logs_root = os.path.join(self.tmp, "root-is-a-file")
        pathlib.Path(logs_root).write_text("x", encoding="utf-8")
        with mock.patch.object(runner, "log", lambda msg: logs.append(msg)):
            entered, _ = runner.fast_enter(logs_root, self.data(self.FRESH), self.FRESH)
        self.assertEqual(entered, 0)
        self.assertTrue(any("быстрый вход" in line for line in logs), logs)

    def test_converter_failure_is_not_raised(self):
        self.connect()
        logs = []
        with mock.patch.object(json_to_db, "convert", side_effect=RuntimeError("boom")), \
                mock.patch.object(runner, "log", lambda msg: logs.append(msg)):
            entered, _ = runner.fast_enter(self.tmp, self.data(self.FRESH), self.FRESH)
        self.assertEqual(entered, 0)
        self.assertTrue(any("RuntimeError" in line for line in logs), logs)


if __name__ == "__main__":
    unittest.main()
