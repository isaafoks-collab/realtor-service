# -*- coding: utf-8 -*-
"""mark_call: после звонка лот-агент исключается из выдачи навсегда.

Запуск: python -m unittest test_mark_call -v
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import mark_call
import owner_classifier
import webapp
from sources import dedup

URL = "https://www.cian.ru/sale/flat/336074082/"
OWNER_RULES = "is_by_homeowner_true; is_owner_true"


def owner_row(url=URL, **overrides):
    row = {
        "url": url, "city": "Одинцово", "source": "cian", "price": 8_500_000,
        "rooms": "2", "author_type": "собственник", "is_owner": 1,
        "agent_risk": 0, "is_by_homeowner": 1, "verdict": 1,
        "verdict_rules": OWNER_RULES,
    }
    row.update(overrides)
    return row


class MarkCallCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mark_call_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        db_schema.ensure(self.conn)
        self.rules = owner_classifier.load_rules()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def insert(self, **overrides):
        row = owner_row(**overrides)
        self.conn.execute(
            "INSERT INTO listings (url, city, source, price, rooms, "
            "author_type, is_owner, agent_risk, is_by_homeowner, verdict, "
            "verdict_rules) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            tuple(row[key] for key in (
                "url", "city", "source", "price", "rooms", "author_type",
                "is_owner", "agent_risk", "is_by_homeowner", "verdict",
                "verdict_rules")))
        self.conn.commit()
        return row

    def lot(self, url=URL):
        row = self.conn.execute(
            "SELECT verdict, verdict_rules FROM listings WHERE url=?",
            (url,)).fetchone()
        return tuple(row) if row else None

    def incident(self, source):
        return self.conn.execute(
            "SELECT status, success_count, failure_count, incident_count, "
            "last_incident_at, last_incident FROM source_health "
            "WHERE source=?", (source,)).fetchone()

    def test_agent_mark_excludes_from_search_and_records_incident(self):
        self.insert()
        # Лот слит из двух источников; у ЦИАН уже есть строка здоровья.
        dedup.record_health(self.conn, {"source": "cian", "status": "ok",
                                        "count": 10})
        for source, source_id in (("cian", "336074082"), ("yandex", "555")):
            self.conn.execute(
                "INSERT INTO raw_listings (source, source_id, fetched_at) "
                "VALUES (?,?,?)", (source, source_id, "2026-12-01T00:00:00"))
            self.conn.execute(
                "INSERT INTO listing_sources (listing_id, source, source_id, "
                "first_seen, last_seen) VALUES (?,?,?,?,?)",
                (URL, source, source_id, "2026-12-01T00:00:00",
                 "2026-12-01T00:00:00"))
        self.conn.commit()
        before = webapp.search(self.db, city="Одинцово")
        self.assertEqual([item["url"] for item in before["items"]], [URL])

        outcome = mark_call.mark_call(
            self.conn, URL, "agent", note="ответило агентство", apply=True,
            marked_at="2026-12-01T12:00:00+00:00")

        self.assertTrue(outcome["changed"])
        self.assertEqual(outcome["sources"], ["cian", "yandex"])
        self.assertEqual(self.lot(), (2, "human_marked_agent"))
        after = webapp.search(self.db, city="Одинцово")
        self.assertEqual(after["total"], 0)
        self.assertEqual(after["items"], [], "агент остался в выдаче")

        for source in ("cian", "yandex"):
            status, success, failure, count, at, text = self.incident(source)
            self.assertEqual(count, 1, source)
            self.assertEqual(at, "2026-12-01T12:00:00+00:00")
            self.assertIn("human_marked_agent " + URL, text)
            self.assertIn("было: verdict=1 (" + OWNER_RULES + ")", text)
            self.assertIn("ответило агентство", text)
            # Инцидент — не сбой сбора: счётчики здоровья не тронуты.
            self.assertEqual(failure, 0)
        status, success, failure, count, at, text = self.incident("cian")
        self.assertEqual((status, success), ("ok", 1))

    def test_mark_survives_reclassification(self):
        """Метка человека финальна: полный прогон и пересчёт при слиянии
        не возвращают лот в собственники, хотя isByHomeowner=1."""
        self.insert()
        mark_call.mark_call(self.conn, URL, "agent", apply=True)

        stats = owner_classifier.run(self.conn, {}, apply=True)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(self.lot(), (2, "human_marked_agent"))

        self.conn.execute(
            "INSERT INTO raw_listings (source, source_id, is_by_homeowner, "
            "is_calltracking_enabled, fetched_at) VALUES (?,?,?,?,?)",
            ("yandex", "555", 1, 0, "2026-12-01T00:00:00"))
        self.conn.execute(
            "INSERT INTO listing_sources (listing_id, source, source_id, "
            "first_seen, last_seen) VALUES (?,?,?,?,?)",
            (URL, "yandex", "555", "2026-12-01T00:00:00",
             "2026-12-01T00:00:00"))
        self.conn.commit()
        verdict, rules_text = dedup.recalc_listing(
            self.conn, URL, self.rules, {}, {})
        self.assertEqual((verdict, rules_text), (2, "human_marked_agent"))
        self.assertEqual(self.lot(), (2, "human_marked_agent"))

    def test_second_mark_is_one_incident(self):
        self.insert()
        mark_call.mark_call(self.conn, URL, "agent", apply=True)
        again = mark_call.mark_call(self.conn, "336074082", "agent",
                                    apply=True)
        self.assertFalse(again["changed"])
        self.assertEqual(self.lot(), (2, "human_marked_agent"))
        self.assertEqual(self.incident("cian")[3], 1)

    def test_dry_run_writes_nothing(self):
        self.insert()
        outcome = mark_call.mark_call(self.conn, URL, "agent")
        self.assertEqual(outcome["after"],
                         {"verdict": 2, "verdict_rules": "human_marked_agent"})
        self.assertEqual(self.lot(), (1, OWNER_RULES))
        self.assertEqual(self.incident("cian"), None)

    def test_falls_back_to_listing_source(self):
        """Слияний нет — инцидент получает источник строки."""
        self.insert(url="https://realty.yandex.ru/offer/123/", source="yandex")
        mark_call.mark_call(
            self.conn, "https://realty.yandex.ru/offer/123/", "agent",
            apply=True)
        self.assertEqual(self.incident("yandex")[3], 1)
        self.assertEqual(self.incident("cian"), None)

    def test_resolves_url_or_id(self):
        self.insert()
        self.assertEqual(mark_call.resolve_listing(self.conn, URL), URL)
        self.assertEqual(mark_call.resolve_listing(self.conn, "336074082"),
                         URL)
        self.assertIsNone(mark_call.resolve_listing(self.conn, "42"))

    def test_ambiguous_id_is_an_error(self):
        self.insert(url="https://t.me/one/77/", source="telegram")
        self.insert(url="https://t.me/two/77/", source="telegram")
        with self.assertRaises(ValueError):
            mark_call.resolve_listing(self.conn, "77")

    def test_unknown_result_is_rejected(self):
        self.insert()
        with self.assertRaises(ValueError):
            mark_call.mark_call(self.conn, URL, "owner", apply=True)
        self.assertEqual(self.lot(), (1, OWNER_RULES))


class MarkCallCliCase(unittest.TestCase):
    def test_cli_without_apply_keeps_lot(self):
        tmp = tempfile.mkdtemp(prefix="mark_call_cli_")
        db = os.path.join(tmp, "listings.db")
        conn = sqlite3.connect(db)
        db_schema.ensure(conn)
        row = owner_row()
        conn.execute(
            "INSERT INTO listings (url, city, source, price, verdict, "
            "verdict_rules) VALUES (?,?,?,?,?,?)",
            (row["url"], row["city"], row["source"], row["price"], 1,
             OWNER_RULES))
        conn.commit()
        conn.close()
        try:
            code = mark_call.main(["--db", db, "--url", "336074082",
                                   "--result", "agent"])
            self.assertEqual(code, 0)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute(
                "SELECT verdict, verdict_rules FROM listings").fetchone(),
                (1, OWNER_RULES))
            code = mark_call.main(["--db", db, "--url", "336074082",
                                   "--result", "agent", "--apply"])
            self.assertEqual(code, 0)
            self.assertEqual(conn.execute(
                "SELECT verdict, verdict_rules FROM listings").fetchone(),
                (2, "human_marked_agent"))
            conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
