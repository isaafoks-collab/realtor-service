# -*- coding: utf-8 -*-
"""Тесты поиска: обогащение, backfill, price_history, API и страница.

Всё офлайн: временная база, фикстуры из реальных форм ЦИАН/Яндекса.
Запуск: python -m unittest test_search_app -v
"""
import json
import datetime
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "scripts"))

import backfill_enrich
import db_schema
import enrich
import webapp

CIAN_RAW = {
    "id": 111,
    "totalArea": "68.4",
    "livingArea": "48.0",
    "kitchenArea": "9.5",
    "floorNumber": 5,
    "balconiesCount": 1,
    "loggiasCount": 0,
    "isByHomeowner": True,
    "isCalltrackingEnabled": True,
    "addedTimestamp": 1795939302,
    "bargainTerms": {"price": 5387200},
    "building": {"floorsCount": 8, "buildYear": 1961, "materialType": "brick"},
    "description": "Продаю без риэлторов. Свежий ремонт, никто не жил. "
                   "Внесён аванс. Студия? нет, две комнаты.",
}

STUDIO_RAW = {
    "id": 222,
    "totalArea": {"value": "18.7"},
    "floorNumber": 3,
    "isByHomeowner": False,
    "isCalltrackingEnabled": False,
    "addedTimestamp": 1795900000,
    "bargainTerms": {"price": 3000000},
    "building": {"floorsCount": 17, "buildYear": 2024,
                 "materialType": "monolith"},
    "newbuilding": {"house": {"isFinished": False,
                              "finishDate": {"year": 2027, "quarter": 2}}},
    "description": "Студия без отделки, нужна косметика. Сдача 2027.",
}

EMPTY_REC = {"city": "Саратов", "raw": {}}


def cian_rec(lid, raw):
    return {"city": "Одинцово", "raw": raw}


def make_db(path):
    conn = sqlite3.connect(path)
    db_schema.ensure(conn)
    return conn


class TestEnrich(unittest.TestCase):
    def test_string_area(self):
        values = enrich.enrich("111", cian_rec("111", CIAN_RAW))
        self.assertEqual(values["total_area"], 68.4)
        self.assertEqual(values["living_area"], 48.0)
        self.assertEqual(values["kitchen_area"], 9.5)

    def test_dict_area(self):
        values = enrich.enrich("222", cian_rec("222", STUDIO_RAW))
        self.assertEqual(values["total_area"], 18.7)

    def test_house_fields(self):
        values = enrich.enrich("111", cian_rec("111", CIAN_RAW))
        self.assertEqual(values["floor_number"], 5)
        self.assertEqual(values["floors_count"], 8)
        self.assertEqual(values["build_year"], 1961)
        self.assertEqual(values["building_material"], "кирпич")
        self.assertEqual(values["balconies_count"], 1)
        self.assertEqual(values["loggias_count"], 0)
        self.assertEqual(values["is_by_homeowner"], 1)
        self.assertEqual(values["is_calltracking_enabled"], 1)

    def test_condition_notes(self):
        values = enrich.enrich("111", cian_rec("111", CIAN_RAW))
        self.assertEqual(values["condition_notes"], "свежий ремонт; никто не жил")

    def test_deal_flags(self):
        values = enrich.enrich("111", cian_rec("111", CIAN_RAW))
        self.assertIn("внесён аванс", values["deal_flags"])
        values = enrich.enrich("222", cian_rec("222", STUDIO_RAW))
        self.assertIn("студия", values["deal_flags"])
        self.assertIn("потенциал торга", values["deal_flags"])
        self.assertIn("строится", values["deal_flags"])

    def test_studio_needs_empty_rooms(self):
        self.assertIsNone(enrich.deal_flags("продаётся студия", "2", None))
        self.assertIn("студия", enrich.deal_flags("продаётся студия", None, None))

    def test_newbuilding_status(self):
        values = enrich.enrich("222", cian_rec("222", STUDIO_RAW))
        self.assertEqual(values["newbuilding_status"], "строится, сдача: 2027, 2 кв.")
        finished = {"newbuilding": {"house": {"isFinished": True,
                                              "finishDate": {"year": 2025,
                                                             "quarter": 4}}}}
        self.assertEqual(enrich.newbuilding_status(finished), "сдан (2025, 4 кв.)")

    def test_price_and_captured_at(self):
        values = enrich.enrich("111", cian_rec("111", CIAN_RAW))
        self.assertEqual(values["price"], 5387200)
        self.assertEqual(values["captured_at"], "2026-11-29T08:01:42+00:00")

    def test_empty_stays_empty(self):
        values = enrich.enrich("999", EMPTY_REC)
        for column in enrich.ENRICH_COLUMNS:
            self.assertIsNone(values[column], column)
        self.assertIsNone(values["price"])
        self.assertIsNone(values["captured_at"])

    def test_yandex_area_and_date(self):
        rec = {"city": "Саратов", "area": 40, "floor": 4, "floors_total": 9,
               "price": 2990000, "is_owner": 1,
               "published": "2026-10-21T08:19:26Z",
               "raw": {"area": 40, "floorNumber": 4, "floorsCount": 9,
                       "price": 2990000, "creationDate": "2026-10-21T08:19:26Z",
                       "description": "Просторная квартира"}}
        values = enrich.enrich("y_1", rec)
        self.assertEqual(values["total_area"], 40.0)
        self.assertEqual(values["floor_number"], 4)
        self.assertEqual(values["floors_count"], 9)
        self.assertEqual(values["is_by_homeowner"], 1)
        self.assertEqual(values["captured_at"], "2026-10-21T08:19:26+00:00")


class TestBackfill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="enrich_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = make_db(self.db)
        self.conn.execute(
            "INSERT INTO listings (url, city, title, price, rooms, area, source) "
            "VALUES (?,?,?,?,?,?,?)",
            ("https://www.cian.ru/sale/flat/111/", "Одинцово",
             "старый заголовок", 5000000, "2", 68.4, "cian"))
        self.conn.execute(
            "INSERT INTO listings (url, city, title, price, rooms, area, source) "
            "VALUES (?,?,?,?,?,?,?)",
            ("https://www.cian.ru/sale/flat/222/", "Одинцово", "", 3000000,
             None, 18.7, "cian"))
        self.conn.commit()
        self.listings = {
            "111": cian_rec("111", CIAN_RAW),
            "222": cian_rec("222", STUDIO_RAW),
            "999": EMPTY_REC,
        }

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _row(self, lid):
        return self.conn.execute(
            "SELECT price, title, total_area, build_year, building_material, "
            "condition_notes, deal_flags, description_short "
            "FROM listings WHERE url=?",
            ("https://www.cian.ru/sale/flat/%s/" % lid,)).fetchone()

    def test_dry_run_writes_nothing(self):
        stats = backfill_enrich.run(self.conn, self.listings, apply=False)
        self.assertEqual(stats["matched"], 2)
        self.assertEqual(stats["missing"], 1)
        self.assertIsNone(self._row("111")[2])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM price_history").fetchone()[0], 0)

    def test_apply_fills_and_keeps_old_columns(self):
        stats = backfill_enrich.run(self.conn, self.listings, apply=True)
        self.assertEqual(stats["enriched"], 2)
        self.assertEqual(stats["price_points"], 2)
        price, title, area, year, material, condition, flags, short = self._row("111")
        self.assertEqual(price, 5000000)          # цену не трогаем
        self.assertEqual(title, "старый заголовок")
        self.assertEqual(area, 68.4)
        self.assertEqual(year, 1961)
        self.assertEqual(material, "кирпич")
        self.assertEqual(condition, "свежий ремонт; никто не жил")
        self.assertIn("внесён аванс", flags)
        self.assertTrue(short.startswith("Продаю без риэлторов"))

    def test_price_point_uses_publication_date(self):
        backfill_enrich.run(self.conn, self.listings, apply=True)
        point = self.conn.execute(
            "SELECT price, captured_at FROM price_history WHERE listing_id=?",
            ("https://www.cian.ru/sale/flat/111/",)).fetchone()
        self.assertEqual(point[0], 5387200)
        self.assertEqual(point[1], "2026-11-29T08:01:42+00:00")

    def test_second_run_does_not_duplicate_points(self):
        backfill_enrich.run(self.conn, self.listings, apply=True)
        stats = backfill_enrich.run(self.conn, self.listings, apply=True)
        self.assertEqual(stats["price_points"], 0)
        self.assertEqual(stats["price_exists"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM price_history").fetchone()[0], 2)

    def test_empty_json_does_not_wipe(self):
        backfill_enrich.run(self.conn, self.listings, apply=True)
        before = self._row("111")
        backfill_enrich.run(self.conn, {"111": {"city": "Одинцово", "raw": {}}},
                            apply=True)
        self.assertEqual(self._row("111"), before)


class TestSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="search_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        conn = make_db(cls.db)
        rows = [
            ("https://example/1/", "Одинцово", 5000000, "2", 60.0, 3, 9,
             1961, "кирпич", 1, 1, "ул. Ленина, 1", "+79990000001",
             "https://img/1.jpg", "2026-11-01", "Свежий ремонт. Внесён аванс.",
             "свежий ремонт", None, "внесён аванс"),
            ("https://example/2/", "Одинцово", 3000000, None, 18.7, 3, 17,
             2024, "монолит", 0, 0, "ул. Мира, 2", None,
             None, "2026-11-02", "Студия без отделки.",
             "без отделки", "строится, сдача: 2027, 2 кв.",
             "студия; новостройка: строится, сдача: 2027, 2 кв."),
            ("https://example/3/", "Москва", 9000000, "3", 80.0, None, None,
             None, None, None, None, None, None, None, None, None, None, None,
             None),
        ]
        conn.executemany(
            "INSERT INTO listings (url, city, price, rooms, total_area, "
            "floor_number, floors_count, build_year, building_material, "
            "is_by_homeowner, is_calltracking_enabled, address, phone, "
            "photo_url, published_at, description_short, condition_notes, "
            "newbuilding_status, deal_flags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute("UPDATE listings SET verdict=1")
        conn.execute(
            "INSERT INTO listings (url, city, price, rooms, verdict) "
            "VALUES (?,?,?,?,?)",
            ("https://example/agent/", "Одинцово", 1000000, "2", 2))
        conn.execute(
            "INSERT INTO price_history (listing_id, price, captured_at) "
            "VALUES (?,?,?)", ("https://example/1/", 5500000,
                               "2026-11-01T00:00:00+00:00"))
        conn.execute(
            "INSERT INTO price_history (listing_id, price, captured_at) "
            "VALUES (?,?,?)", ("https://example/1/", 5000000,
                               "2026-11-20T00:00:00+00:00"))
        conn.execute(
            "INSERT INTO price_history (listing_id, price, captured_at) "
            "VALUES (?,?,?)", ("https://example/2/", 3000000,
                               "2026-11-02T00:00:00+00:00"))
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_city_filter_and_sort_asc(self):
        result = webapp.search(self.db, city="Одинцово", sort="price_asc", limit=10)
        self.assertEqual(result["total"], 2)
        self.assertEqual([i["price"] for i in result["items"]], [3000000, 5000000])

    def test_sort_desc(self):
        result = webapp.search(self.db, city="Одинцово", sort="price_desc", limit=10)
        self.assertEqual([i["price"] for i in result["items"]], [5000000, 3000000])

    def test_agent_lots_excluded_from_search(self):
        # В фикстуре есть агентский лот за 1 000 000 — он не должен попасть.
        result = webapp.search(self.db, city="Одинцово", limit=10)
        self.assertEqual(result["total"], 2)
        prices = [item["price"] for item in result["items"]]
        self.assertNotIn(1000000, prices)

    def test_rooms_filter(self):
        result = webapp.search(self.db, city="Одинцово", rooms="2", limit=10)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["price"], 5000000)

    def test_studio_filter(self):
        result = webapp.search(self.db, city="Одинцово", rooms="studio", limit=10)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["rooms_label"], "студия")

    def test_limit(self):
        self.assertEqual(len(webapp.search(self.db, limit=1)["items"]), 1)
        self.assertEqual(webapp.search(self.db, limit=999)["limit"], 50)

    def test_price_change_two_points(self):
        result = webapp.search(self.db, city="Одинцово", sort="price_desc", limit=10)
        change = result["items"][0]["price_change"]
        self.assertEqual(change["delta"], -500000)
        self.assertEqual(change["direction"], "down")
        self.assertAlmostEqual(change["percent"], -9.0909, places=3)

    def test_single_point_has_no_dynamics(self):
        result = webapp.search(self.db, city="Одинцово", sort="price_asc", limit=10)
        item = result["items"][0]
        self.assertEqual(len(item["price_history"]), 1)
        self.assertIsNone(item["price_change"])

    def test_flags_and_seller(self):
        result = webapp.search(self.db, city="Одинцово", sort="price_desc", limit=10)
        owner = result["items"][0]
        self.assertTrue(owner["has_deal_flags"])
        self.assertEqual(owner["seller_label"], "собственник")
        self.assertEqual(owner["is_calltracking_enabled"], 1)
        studio = result["items"][1]
        self.assertIn("студия", studio["deal_flags"])
        self.assertEqual(studio["seller_label"], "агент или агентство")

    def test_missing_fields_are_null_not_invented(self):
        result = webapp.search(self.db, city="Москва", limit=10)
        item = result["items"][0]
        for key in ("build_year", "building_material", "address", "phone",
                    "photo_url", "description_short", "newbuilding_status"):
            self.assertIsNone(item[key], key)
        self.assertFalse(item["has_deal_flags"])

    def test_page_renders(self):
        page = webapp.render_page(self.db, {"city": "Одинцово",
                                            "sort": "price_asc", "limit": "10"})
        self.assertIn("5 000 000 ₽", page)
        self.assertIn("↓", page)
        self.assertIn("динамика появится после следующих прогонов парсера", page)
        self.assertIn("звонок через ЦИАН", page)
        self.assertIn("студия", page)
        self.assertIn("—", page)


class TestHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="http_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        conn = make_db(cls.db)
        conn.execute(
            "INSERT INTO listings (url, city, price, rooms, total_area, "
            "source, verdict) "
            "VALUES (?,?,?,?,?,?,?)",
            ("https://example/1/", "Одинцово", 5000000, "2", 60.0, "cian", 1))
        conn.commit()
        conn.close()
        webapp.Handler.db_path = cls.db
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_api_search(self):
        city = urllib.parse.quote("Одинцово")
        url = "http://127.0.0.1:%d/api/search?city=%s&limit=3" % (self.port, city)
        with urllib.request.urlopen(url, timeout=10) as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["price"], 5000000)

    def test_api_rejects_bad_rooms(self):
        url = "http://127.0.0.1:%d/api/search?rooms=abc" % self.port
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(url, timeout=10)
        self.assertEqual(ctx.exception.code, 400)

    def test_healthz(self):
        url = "http://127.0.0.1:%d/healthz" % self.port
        with urllib.request.urlopen(url, timeout=10) as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["listings"], 1)
        self.assertIn(payload["journal_mode"], ("wal", "memory", "delete"))
        # наружная проверка (workflow site-check): свежесть базы и возраст копии
        self.assertIn("fresh_min", payload)
        self.assertIsNone(payload["backup_age_h"])   # папки backups/ рядом нет

    def test_healthz_reports_freshness_and_backup_age(self):
        backups = os.path.join(self.tmp, "backups")
        os.makedirs(backups, exist_ok=True)
        copy = os.path.join(backups, "listings_backup_2026-12-03.sqlite.gz")
        path = os.path.join(self.tmp, "absent.db")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE listings SET last_seen=?",
                     (datetime.datetime.now(datetime.timezone.utc).isoformat(),))
        conn.commit()
        conn.close()
        try:
            with open(copy, "wb") as handle:
                handle.write(b"copy")
            url = "http://127.0.0.1:%d/healthz" % self.port
            with urllib.request.urlopen(url, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertLess(payload["backup_age_h"], 1)
            self.assertEqual(payload["fresh_min"], 0.0)
            # старая копия = утренний прогон не работает: возраст честный
            stale = time.time() - 48 * 3600
            os.utime(copy, (stale, stale))
            self.assertAlmostEqual(webapp.backup_age_hours(path), 48.0, delta=0.1)
            self.assertIsNone(webapp.backup_age_hours(
                os.path.join(self.tmp, "no-such-dir", "listings.db")))
        finally:
            shutil.rmtree(backups, ignore_errors=True)

    def test_healthz_missing_db(self):
        original = webapp.Handler.db_path
        webapp.Handler.db_path = os.path.join(self.tmp, "absent.db")
        try:
            url = "http://127.0.0.1:%d/healthz" % self.port
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url, timeout=10)
            self.assertEqual(ctx.exception.code, 503)
            payload = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(payload["status"], "error")
            ctx.exception.close()
        finally:
            webapp.Handler.db_path = original

    def test_health_liveness(self):
        # /health — живость процесса: 200 "ok" даже без базы (в отличие от /healthz)
        original = webapp.Handler.db_path
        webapp.Handler.db_path = os.path.join(self.tmp, "absent.db")
        try:
            url = "http://127.0.0.1:%d/health" % self.port
            with urllib.request.urlopen(url, timeout=10) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read().decode("utf-8"), "ok")
        finally:
            webapp.Handler.db_path = original

    def test_page(self):
        city = urllib.parse.quote("Одинцово")
        url = "http://127.0.0.1:%d/?city=%s" % (self.port, city)
        with urllib.request.urlopen(url, timeout=10) as response:
            self.assertEqual(response.status, 200)
            page = response.read().decode("utf-8")
        self.assertIn("5 000 000 ₽", page)
        self.assertIn("Одинцово", page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
