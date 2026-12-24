# -*- coding: utf-8 -*-
"""Скоринг лота, первая версия (24.12.2026, блок 5.1): свежесть, цена к
медиане, наличие оффера. Всё офлайн, база во временном каталоге.

Запуск: python -m unittest test_scoring"""
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import db_schema
import scoring

NOW = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()


def lot(age_h=1.0, price=5_000_000, area=50.0, **extra):
    stamp = (NOW - timedelta(hours=age_h)).isoformat()
    row = {"price": price, "total_area": area, "rooms": 2,
           "published_at": stamp, "detected_at": stamp}
    row.update(extra)
    return row


class Steps(unittest.TestCase):
    def test_freshness_falls_with_age(self):
        points = [scoring.freshness_points(age) for age in (0, 2, 6, 12, 24, 72, 200)]
        self.assertEqual(points, sorted(points, reverse=True))
        self.assertEqual((points[0], points[-1]), (40, 0))
        self.assertEqual(scoring.freshness_points(None), 0)

    def test_cheaper_than_median_scores_more(self):
        points = [scoring.price_points(dev)
                  for dev in (-40, -15, -7, 0, 7, 15, 40)]
        self.assertEqual(points, sorted(points, reverse=True))
        self.assertEqual((points[0], points[-1]), (40, 0))
        self.assertEqual(scoring.price_points(None), 0)

    def test_offer_points_count_filled_fields(self):
        full = scoring.score_lot(lot(address="ул. Можайская, 7", floor_number=3,
                                     description_short="Продаю", phone="+79990000001"),
                                 now=NOW_TS)
        self.assertEqual(full["offer"], 20)
        empty = scoring.score_lot(lot(), now=NOW_TS)
        self.assertEqual(empty["offer"], 4)          # только площадь
        self.assertEqual(scoring.score_lot(lot(area=5.0), now=NOW_TS)["offer"], 0)

    def test_price_per_m2_ignores_typos(self):
        self.assertEqual(scoring.price_m2({"price": 6000000, "total_area": 60}), 100000.0)
        self.assertIsNone(scoring.price_m2({"price": 6000000, "total_area": 6}))
        self.assertIsNone(scoring.price_m2({"price": None, "total_area": 60}))

    def test_total_is_capped_and_shared_phone_is_punished(self):
        best = scoring.score_lot(
            lot(age_h=0.5, price=4_000_000, address="ул. Можайская, 7", floor_number=3,
                description_short="Продаю", phone="+79990000001"),
            median=120000.0, now=NOW_TS)
        self.assertEqual((best["points"], best["label"]), (100, "горячий"))
        self.assertEqual(best["deviation_pct"], -33.3)
        punished = scoring.score_lot(
            lot(age_h=0.5, address="ул. Можайская, 7", floor_number=3,
                description_short="Продаю", phone="+79990000001"),
            median=120000.0, shared=4, now=NOW_TS)
        self.assertEqual((punished["points"], punished["penalty"]), (70, 30))
        # старый лот без медианы: только баллы за площадь
        old = scoring.score_lot(lot(age_h=200), now=NOW_TS)
        self.assertEqual((old["points"], old["label"]), (4, "обычный"))


class Medians(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scoring_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        self.addCleanup(conn.close)
        self.conn = conn
        scoring.reset_cache()
        self.addCleanup(scoring_reset)

    def add(self, index, city, rooms, per_m2, area=50.0):
        stamp = (NOW - timedelta(days=2, minutes=index)).isoformat()
        self.conn.execute(
            "INSERT INTO listings (url, city, rooms, price, total_area, published_at)"
            " VALUES (?,?,?,?,?,?)",
            ("https://www.cian.ru/sale/flat/%d/" % index, city, rooms,
             per_m2 * area, area, stamp))
        self.conn.commit()

    def test_median_by_rooms_and_fallback_to_the_city(self):
        for index in range(6):
            self.add(index, "Одинцово", 2, 100000.0 + index * 1000)
        self.add(10, "Одинцово", 3, 150000.0)         # одна трёшка — мало для медианы
        self.add(11, "Одинцово", 2, 9999999.0)        # старая: вне окна — не мешает
        self.conn.execute("UPDATE listings SET published_at = ? WHERE url = ?",
                          ((NOW - timedelta(days=40)).isoformat(),
                           "https://www.cian.ru/sale/flat/11/"))
        self.conn.commit()
        table = scoring.medians(self.db, "Одинцово", now=NOW_TS, cache=False)
        # по двушкам — их медиана; общая по городу — и по одной трёшке тоже
        self.assertEqual(table, {None: 103000.0, "2": 102500.0})
        self.assertEqual(scoring.median_for(table, 2), 102500.0)
        self.assertEqual(scoring.median_for(table, 3), 103000.0)   # своей нет — общая
        self.assertIsNone(scoring.median_for(None, 2))

    def test_city_without_data_gives_no_median(self):
        self.assertIsNone(scoring.medians(self.db, "Химки", now=NOW_TS, cache=False))

    def test_median_is_cached_between_calls(self):
        for index in range(5):
            self.add(index, "Одинцово", 2, 100000.0)
        first = scoring.medians(self.db, "Одинцово", now=NOW_TS)
        with mock.patch.object(scoring.sqlite3, "connect",
                               side_effect=AssertionError("база не нужна")):
            second = scoring.medians(self.db, "Одинцово", now=NOW_TS)
        self.assertEqual(first, second)

    def test_median_query_uses_the_published_index(self):
        plan = " ".join(row[3] for row in self.conn.execute(
            "EXPLAIN QUERY PLAN SELECT rooms FROM listings INDEXED BY "
            "idx_listings_published_at WHERE published_at >= ? AND city = ?",
            ("2026-11-24", "Одинцово")))
        self.assertIn("idx_listings_published_at", plan)


def scoring_reset():
    scoring.reset_cache()


if __name__ == "__main__":
    unittest.main()
