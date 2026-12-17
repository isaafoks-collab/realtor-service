# -*- coding: utf-8 -*-
"""Журнал слияний cluster_merges и правило «разные квартиры одного дома не
склеивать» (17.12.2026).

Запуск: python -m unittest test_cluster_merges -v
"""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
from scripts import merge_cian_duplicates as mcd
from sources import dedup
from sources.base import RawListing

CADASTRAL = "50:20:0010334:123"
HOME = "Одинцово, ул. Ленина, д. 12"


def make_raw(source, source_id, **overrides):
    data = {
        "source": source,
        "source_id": source_id,
        "city": "Одинцово",
        "address": HOME,
        "price": 9_500_000,
        "rooms": "2",
        "area": 54.0,
        "phone": "+79161234567",
        "is_owner_hint": 1,
        "description": "2-комн, 54 кв.м., ул. Ленина 12",
        "url": "https://example.test/%s/%s" % (source, source_id),
        "cadastral_number": CADASTRAL,
        "author_type": "OWNER",
        "is_by_homeowner": 1,
        "is_calltracking_enabled": 0,
        "phone_is_calltracking": 0,
        "raw_json": {"description": "2-комн, 54 кв.м."},
    }
    data.update(overrides)
    return RawListing(**data)


class ApartmentRuleCase(unittest.TestCase):
    def test_apartment_of_key(self):
        key = dedup.normalize_address(HOME + ", кв. 45", "Одинцово")
        self.assertIn("кв45", key)
        self.assertEqual(dedup.apartment_of(key), "45")
        self.assertEqual(dedup.apartment_of("12 кв45а ленина ул"), "45а")
        self.assertEqual(dedup.apartment_of(
            dedup.normalize_address(HOME + ", квартира 46", "Одинцово")), "46")
        # корпус — не квартира; без квартиры — None
        self.assertIsNone(dedup.apartment_of("12 к1 ленина ул"))
        self.assertIsNone(dedup.apartment_of(dedup.normalize_address(HOME, "Одинцово")))
        self.assertIsNone(dedup.apartment_of(None))

    def test_same_apartment_only_when_both_known(self):
        self.assertTrue(dedup.same_apartment("12 кв45 ленина ул", "12 кв45 ленина ул"))
        self.assertTrue(dedup.same_apartment("12 кв45 ленина ул", "12 ленина ул"))
        self.assertTrue(dedup.same_apartment(None, "12 кв45 ленина ул"))
        self.assertFalse(dedup.same_apartment("12 кв45 ленина ул", "12 кв46 ленина ул"))


class DedupJournalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cluster_merges_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        db_schema.ensure(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()[0]

    def journal(self):
        return [tuple(row) for row in self.conn.execute(
            "SELECT keep_url, gone_url, source, source_id, reason, merge_key "
            "FROM cluster_merges ORDER BY id")]

    def urls(self):
        return sorted(row[0] for row in self.conn.execute("SELECT url FROM listings"))

    def test_other_apartment_is_not_merged_by_cadastral(self):
        first = make_raw("cian", "111", address=HOME + ", кв. 45")
        dedup.run(self.conn, [first])
        # та же площадь, комнаты и цена: удержать от склейки может только
        # правило «разные квартиры»
        other = make_raw("yandex", "222", address=HOME + ", кв. 46")
        stats = dedup.run(self.conn, [other])
        self.assertEqual(self.urls(), [first.url, other.url])
        self.assertEqual(stats["refused_apartment"], 1)
        self.assertEqual(sum(stats["merged"].values()), 0)
        rows = self.journal()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (first.url, None, "yandex", "222",
                                   "refused_apartment", CADASTRAL))
        # повторный сбор не плодит отказы
        again = dedup.run(self.conn, [first, other])
        self.assertEqual(len(self.urls()), 2)
        self.assertEqual(again["refused_apartment"], 0)
        self.assertEqual(len(self.journal()), 1)

    def test_same_apartment_merges_and_is_journaled(self):
        first = make_raw("cian", "111", address=HOME + ", кв. 45")
        second = make_raw("yandex", "222", address=HOME + ", квартира 45")
        stats = dedup.run(self.conn, [first, second])
        self.assertEqual(self.urls(), [first.url])
        rows = self.journal()
        self.assertEqual(len(rows), 1)
        keep, gone, source, source_id, reason, key = rows[0]
        self.assertEqual((keep, gone, source, source_id), (first.url, None, "yandex", "222"))
        self.assertIn(reason, ("cadastral", "address"))
        self.assertEqual(stats["merged"][reason], 1)
        # адресу лота квартира известна, новой карточке — нет: склейка разрешена
        third = make_raw("telegram", "channel:3", address=HOME)
        dedup.run(self.conn, [third])
        self.assertEqual(self.urls(), [first.url])
        self.assertEqual(len(self.journal()), 2)
        self.assertEqual(self.journal()[1][2], "telegram")

    def test_repeat_of_same_card_is_not_a_merge(self):
        raws = [make_raw("cian", "111"), make_raw("yandex", "222")]
        stats = dedup.run(self.conn, raws)
        self.assertEqual(self.urls(), [raws[0].url])
        self.assertEqual(sum(stats["merged"].values()), 1)
        for _ in range(2):
            again = dedup.run(self.conn, raws)
            self.assertEqual(sum(again["merged"].values()), 0)
        self.assertEqual(len(self.journal()), 1)

    def test_address_path_respects_apartment(self):
        flat47 = make_raw("cian", "111", cadastral_number=None, address=HOME + ", кв. 47")
        flat48 = make_raw("yandex", "222", cadastral_number=None, address=HOME + ", кв. 48")
        dedup.run(self.conn, [flat47, flat48])
        self.assertEqual(self.urls(), [flat47.url, flat48.url])
        same47 = make_raw("telegram", "channel:7", cadastral_number=None,
                          address="Одинцово, улица Ленина, 12, квартира 47")
        dedup.run(self.conn, [same47])
        self.assertEqual(self.urls(), [flat47.url, flat48.url])
        linked = self.one("SELECT COUNT(*) FROM listing_sources WHERE listing_id=?",
                          (flat47.url,))
        self.assertEqual(linked, 2)
        self.assertEqual([row[4] for row in self.journal()], ["address"])

    def test_merge_by_url_is_journaled(self):
        first = make_raw("cian", "111")
        dedup.run(self.conn, [first])
        same_url = make_raw("yandex", "222", url=first.url, cadastral_number=None,
                            address="Одинцово, ул. Победы, д. 5")
        stats = dedup.run(self.conn, [same_url])
        self.assertEqual(self.urls(), [first.url])
        self.assertEqual(stats["merged"]["url"], 1)
        rows = self.journal()
        self.assertEqual(rows[-1][:4], (first.url, None, "yandex", "222"))
        self.assertEqual(rows[-1][4], "url")


class ScriptJournalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cluster_script_")
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        self.keep = "https://www.cian.ru/sale/flat/123456/"
        self.gone = "https://odintsovo.cian.ru/sale/flat/123456/?context=4"
        for url, price, address in ((self.keep, 5_000_000, None),
                                    (self.gone, 5_000_000, "Одинцово, ул. Ленина, 12, кв. 3")):
            conn.execute(
                "INSERT INTO listings (url, city, price, rooms, area, source, "
                "detected_at, address, verdict) VALUES (?,?,?,?,?,?,?,?,?)",
                (url, "Одинцово", price, "2", 54.0, "cian",
                 "2026-12-01T00:00:00+00:00", address, 1))
        conn.execute(
            "INSERT INTO price_history (listing_id, price, captured_at) VALUES (?,?,?)",
            (self.gone, 4_900_000, "2026-11-20T00:00:00+00:00"))
        conn.execute(
            "INSERT INTO notify_queue (url, category, created_at) VALUES (?,?,?)",
            (self.gone, "new_owner", "2026-12-01T00:00:00+00:00"))
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def script(self, *args):
        """Скрипт схлопывания молча (его отчёт — печать в консоль)."""
        with contextlib.redirect_stdout(io.StringIO()):
            return mcd.main(["--db", self.db] + list(args))

    def test_script_writes_merge_journal(self):
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(self.script("--apply", "--no-backup"), 0)
            urls = [row[0] for row in conn.execute("SELECT url FROM listings")]
            self.assertEqual(urls, [self.keep])
            self.assertEqual(conn.execute(
                "SELECT address FROM listings WHERE url=?", (self.keep,)).fetchone()[0],
                "Одинцово, ул. Ленина, 12, кв. 3")
            rows = conn.execute(
                "SELECT keep_url, gone_url, reason, merge_key, moved FROM cluster_merges "
                "ORDER BY id").fetchall()
            self.assertEqual(len(rows), 1)
            keep, gone, reason, key, moved = rows[0]
            self.assertEqual((keep, gone, reason, key),
                             (self.keep, self.gone, "cian_id", self.keep))
            self.assertEqual(json.loads(moved), {"price_history": 1, "notify_queue": 1})
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM price_history WHERE listing_id=?",
                (self.keep,)).fetchone()[0], 1)
        finally:
            conn.close()

    def test_dry_run_writes_nothing(self):
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(self.script(), 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cluster_merges")
                             .fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM listings")
                             .fetchone()[0], 2)
        finally:
            conn.close()


class SchemaCase(unittest.TestCase):
    def test_ensure_creates_journal_and_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        try:
            db_schema.ensure(conn)
            db_schema.ensure(conn)
            columns = [row[1] for row in conn.execute("PRAGMA table_info(cluster_merges)")]
            self.assertEqual(columns[:7], ["id", "at", "keep_url", "gone_url", "source",
                                           "source_id", "reason"])
            db_schema.record_merge(conn, "https://example/a/", "address", merge_key="12 кв3")
            db_schema.record_merge(conn, "https://example/a/", "cian_id",
                                   gone_url="https://example/b/", moved={"price_history": 2})
            rows = conn.execute(
                "SELECT keep_url, gone_url, reason, merge_key, moved, length(at) "
                "FROM cluster_merges ORDER BY id").fetchall()
            self.assertEqual([row[:4] for row in rows], [
                ("https://example/a/", None, "address", "12 кв3"),
                ("https://example/a/", "https://example/b/", "cian_id", None)])
            self.assertIsNone(rows[0][4])
            self.assertEqual(json.loads(rows[1][4]), {"price_history": 2})
            self.assertTrue(all(row[5] >= 20 for row in rows))
        finally:
            conn.close()

    def test_record_merge_on_database_without_journal(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE listings (url TEXT PRIMARY KEY)")
            db_schema.record_merge(conn, "https://example/a/", "refused_apartment")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cluster_merges")
                             .fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
