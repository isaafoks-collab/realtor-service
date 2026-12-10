# -*- coding: utf-8 -*-
"""Один адрес на объявление (10.12.2026): канонический url на входе в базу и
схлопывание накопленных дублей ЦИАН. Всё офлайн.

Запуск: python -m unittest test_cian_urls"""
import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import unittest

import db_schema
import json_to_db
import mark_call
import owner_classifier
from contacts import canonical_url, listing_url
from scripts import merge_cian_duplicates as merge
from sources import cian as cian_adapter
from sources import dedup

CANON = "https://www.cian.ru/sale/flat/333776361/"
VARIANT = "https://odintsovo.cian.ru/sale/flat/333776361/?context=4.uSh_ef77Y8g.c80xY"
INSERT = ("INSERT INTO listings (url, city, source, price, phone, address, "
          "verdict, verdict_rules, detected_at, first_seen, last_seen, is_owner) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")


class TestCanonicalUrl(unittest.TestCase):
    def test_every_address_of_one_offer_gives_one_key(self):
        for url in (VARIANT,
                    "https://odintsovo.cian.ru/sale/flat/333776361/",
                    "http://www.cian.ru/sale/flat/333776361/?context=1.2.3",
                    "https://m.cian.ru/sale/flat/333776361/#first",
                    "https://www.cian.ru/sale/flat/333776361/?mlSearchSessionGuid=abc",
                    "https://www.cian.ru/sale/flat/333776361",
                    "  https://www.cian.ru/sale/flat/333776361/?utm_source=x  "):
            with self.subTest(url=url):
                self.assertEqual(canonical_url(url), CANON)
        self.assertEqual(canonical_url(CANON), CANON)

    def test_other_addresses_are_not_changed(self):
        kept = ("https://realty.yandex.ru/offer/7209995861368143063/",
                "https://vk.com/wall-123_456?w=wall-123_456",
                "https://t.me/odiapartsale/12",
                "https://example.com/sale/flat/5/",
                "https://www.cian.ru/", "https://www.cian.ru/kupit-kvartiru/")
        for url in kept:
            with self.subTest(url=url):
                self.assertEqual(canonical_url(url), url)
        # прежнее правило про mlSearchSessionGuid действует и вне cian.ru
        self.assertEqual(canonical_url("https://x.ru/1?mlSearchSessionGuid=abc"),
                         "https://x.ru/1")

    def test_empty_address(self):
        for url in (None, "", "   "):
            with self.subTest(url=url):
                self.assertEqual(canonical_url(url), "")

    def test_listing_url(self):
        self.assertEqual(listing_url("5", {}), "https://www.cian.ru/sale/flat/5/")
        self.assertEqual(listing_url("5", None), "https://www.cian.ru/sale/flat/5/")
        self.assertEqual(listing_url("333776361", {"url": VARIANT}), CANON)
        self.assertEqual(listing_url("y_7", {"url": "https://realty.yandex.ru/offer/7/"}),
                         "https://realty.yandex.ru/offer/7/")


class PipelineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cian_urls_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = os.path.join(self.tmp, "listings.db")

    def connect(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        db_schema.ensure(conn)
        return conn

    def convert(self, conn, listings):
        with contextlib.redirect_stdout(io.StringIO()):
            json_to_db.convert(conn, listings, set())


class TestPipelineInputs(PipelineCase):
    def setUp(self):
        super().setUp()
        self.conn = self.connect()
        self.addCleanup(self.conn.close)

    def test_converter_writes_one_row_per_offer(self):
        # конвейер: адреса нет (ключ по id), затем запись принесла адрес
        # объявления с поддоменом и параметром поиска — строка та же
        self.convert(self.conn, {"333776361": {
            "city": "Одинцово", "raw": {"bargainTerms": {"price": 100}}}})
        self.convert(self.conn, {"333776361": {
            "city": "Одинцово", "url": VARIANT,
            "raw": {"bargainTerms": {"price": 101}}}})
        rows = self.conn.execute(
            "SELECT url, price FROM listings ORDER BY url").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(CANON, 101)])

    def test_adapter_address_is_the_pipeline_key(self):
        offer = {"id": 333776361, "fullUrl": VARIANT,
                 "bargainTerms": {"price": 100}}
        self.assertEqual(cian_adapter.to_raw(offer, "Одинцово").url, CANON)
        self.assertEqual(cian_adapter.to_raw({"id": 5}, "Одинцово").url,
                         "https://www.cian.ru/sale/flat/5/")

    def test_adapter_run_does_not_create_a_second_row(self):
        # так появились дубли 01.12.2026: строка конвейера + адаптер Фазы 2
        self.convert(self.conn, {"333776361": {
            "city": "Одинцово", "raw": {"bargainTerms": {"price": 100}}}})
        raw = cian_adapter.to_raw(
            {"id": 333776361, "fullUrl": VARIANT,
             "bargainTerms": {"price": 100}}, "Одинцово")
        url, created = dedup.create_listing(
            self.conn, raw, dedup.normalize_address(raw.address, raw.city))
        self.assertEqual((url, created), (CANON, False))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0], 1)

    def test_pasted_platform_link_finds_the_lot(self):
        self.convert(self.conn, {"333776361": {"city": "Одинцово", "raw": {}}})
        self.assertEqual(mark_call.resolve_listing(self.conn, VARIANT), CANON)
        self.assertEqual(mark_call.resolve_listing(self.conn, "333776361"), CANON)
        self.assertIsNone(mark_call.resolve_listing(
            self.conn, "https://odintsovo.cian.ru/sale/flat/999999/?context=4.x"))


class TestMergeDuplicates(PipelineCase):
    def setUp(self):
        super().setUp()
        conn = self.connect()
        self.addCleanup(conn.close)
        self.human = owner_classifier.load_rules()["hard_agent"]["human_mark_rule"]
        variant1 = "https://odintsovo.cian.ru/sale/flat/1/?context=4.a"
        variant2 = "https://khimki.cian.ru/sale/flat/2/?context=4.b"
        conn.executemany(INSERT, [
            # группа 1: строка конвейера старше, у дубля известны телефон и адрес
            ("https://www.cian.ru/sale/flat/1/", "Одинцово", "cian", 100, None, None,
             2, "x", "2026-11-08T16:01:00+00:00", "", "2026-12-08T23:20:00+00:00", 0),
            (variant1, "Одинцово", "cian", 100, "+79001234567",
             "Россия, Московская область, Одинцово, Триумфальная улица, 8",
             2, "x", "2026-12-01T03:39:00+00:00", "2026-12-01T03:39:00+00:00",
             "2026-12-01T03:39:00+00:00", 1),
            # группа 2: метка человека стоит на дубле
            ("https://www.cian.ru/sale/flat/2/", "Химки", "cian", 200, None, None,
             1, "is_owner_true", "2026-11-01T00:00:00+00:00", "",
             "2026-12-09T00:00:00+00:00", 1),
            (variant2, "Химки", "cian", 200, None, None, 2, self.human,
             "2026-12-02T00:00:00+00:00", "", "2026-12-02T00:00:00+00:00", 0),
            # группа 3: канонической строки нет — остаётся ранняя и переименовывается
            ("https://odintsovo.cian.ru/sale/flat/3/?context=1", "Одинцово", "cian",
             300, None, None, 2, "x", "2026-11-01T00:00:00+00:00", "",
             "2026-11-01T00:00:00+00:00", 0),
            ("https://m.cian.ru/sale/flat/3/?context=2", "Одинцово", "cian", 300,
             None, None, 2, "x", "2026-11-05T00:00:00+00:00", "",
             "2026-11-05T00:00:00+00:00", 0),
            # без дублей
            ("https://www.cian.ru/sale/flat/7/", "Одинцово", "cian", 700, None,
             None, 2, "x", "2026-11-01T00:00:00+00:00", "",
             "2026-12-09T00:00:00+00:00", 0),
            ("https://realty.yandex.ru/offer/9/", "Одинцово", "yandex", 900, None,
             None, 1, "is_owner_true", "2026-11-01T00:00:00+00:00", "",
             "2026-12-09T00:00:00+00:00", 1),
        ])
        conn.executemany(
            "INSERT INTO price_history (listing_id, price, captured_at) VALUES (?,?,?)",
            [("https://www.cian.ru/sale/flat/1/", 100, "2026-12-08T00:00:00+00:00"),
             (variant1, 100, "2026-12-01T04:00:00+00:00"),
             (variant1, 99, "2026-12-08T00:00:00+00:00")])   # конфликт: точка уже есть
        conn.executemany(
            "INSERT INTO notify_queue (url, category, chat_id, created_at, delivered_at) "
            "VALUES (?,?,?,?,?)",
            [("https://www.cian.ru/sale/flat/1/", "2-комн", "", "2026-12-08T00:00:00+00:00", None),
             (variant1, "2-комн", "", "2026-12-01T00:00:00+00:00", None),
             (variant1, "2-комн", "", "2026-11-01T00:00:00+00:00", "2026-11-02T00:00:00+00:00")])
        conn.commit()

    def run_merge(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = merge.main(["--db", self.db, "--backup-dir",
                               os.path.join(self.tmp, "backups")] + list(flags))
        return code, out.getvalue()

    def state(self):
        conn = sqlite3.connect(self.db)
        try:
            urls = [row[0] for row in conn.execute("SELECT url FROM listings ORDER BY url")]
            first = conn.execute(
                "SELECT phone, address, first_seen, detected_at, last_seen, is_owner, "
                "verdict, verdict_rules FROM listings WHERE url=?",
                ("https://www.cian.ru/sale/flat/1/",)).fetchone()
            second = conn.execute(
                "SELECT verdict, verdict_rules FROM listings WHERE url=?",
                ("https://www.cian.ru/sale/flat/2/",)).fetchone()
            history = sorted(conn.execute(
                "SELECT listing_id, price FROM price_history ORDER BY listing_id, price").fetchall())
            queue = [tuple(row) for row in conn.execute(
                "SELECT url, delivered_at FROM notify_queue ORDER BY url, created_at")]
            return urls, first, second, history, queue
        finally:
            conn.close()

    def test_update_statement_lists_the_same_columns(self):
        listed = [part.split("=")[0] for part in merge.UPDATE_SQL.split(
            " SET ", 1)[1].split(" WHERE", 1)[0].split(", ")]
        self.assertEqual(listed, list(merge.MERGE_COLUMNS))
        self.assertEqual(listed, list(merge.UPDATE_ORDER))

    def test_dry_run_changes_nothing(self):
        code, out = self.run_merge()
        self.assertEqual(code, 0)
        self.assertIn("групп 3, лишних строк 3", out)
        self.assertIn("режим: DRY-RUN", out)
        # связано с лишними строками: две точки цены и два уведомления
        self.assertIn("price_history 2, notify_queue 2", out)
        urls, first, second, history, queue = self.state()
        self.assertEqual(len(urls), 8)
        self.assertEqual(first[0], None)
        self.assertEqual(len(history), 3)
        self.assertEqual(len(queue), 3)
        # dry-run не оставляет после себя ничего, даже папки копий
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "backups")))

    def test_apply_merges_rows_and_moves_linked_rows(self):
        code, out = self.run_merge("--apply")
        self.assertEqual(code, 0)
        urls, first, second, history, queue = self.state()
        self.assertEqual(urls, [
            "https://realty.yandex.ru/offer/9/",
            "https://www.cian.ru/sale/flat/1/", "https://www.cian.ru/sale/flat/2/",
            "https://www.cian.ru/sale/flat/3/", "https://www.cian.ru/sale/flat/7/"])
        # пустые поля заполнились из дубля, известные не тронуты: первое
        # появление — раннее, первый сбор конвейера — свой, последний — поздний
        self.assertEqual(first, (
            "+79001234567", "Россия, Московская область, Одинцово, Триумфальная улица, 8",
            "2026-12-01T03:39:00+00:00", "2026-11-08T16:01:00+00:00",
            "2026-12-08T23:20:00+00:00", 1, 2, "x"))
        # метка человека с дубля не потерялась
        self.assertEqual(tuple(second), (2, self.human))
        # история цены переехала; точка дубля с уже занятой меткой времени ушла
        self.assertEqual(history, [("https://www.cian.ru/sale/flat/1/", 100),
                                   ("https://www.cian.ru/sale/flat/1/", 100)])
        # ждущее уведомление дубля конфликтовало с уведомлением оставшейся
        # строки; отправленное переехало
        self.assertEqual(queue, [
            ("https://www.cian.ru/sale/flat/1/", "2026-11-02T00:00:00+00:00"),
            ("https://www.cian.ru/sale/flat/1/", None)])
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, "backups"))), 1)
        self.assertIn("удалено дублей 3, переименовано в канонический адрес 1", out)
        self.assertIn("price_history 2", out)
        self.assertIn("price_history 1", out.split("уникального ключа")[-1])

    def test_second_run_has_nothing_to_do(self):
        self.run_merge("--apply", "--no-backup")
        code, out = self.run_merge("--apply")
        self.assertEqual(code, 0)
        self.assertIn("запись не нужна", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
