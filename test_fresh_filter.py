# -*- coding: utf-8 -*-
"""Фильтр свежести 48 часов и заглушка пустой выдачи (17.12.2026).

Витрина gh-pages показывает только лоты, обнаруженные за последние 48 часов;
страница поиска — то же по умолчанию (выбор «Свежесть»); /api/search — по
параметру fresh. Пусто в окне — заглушка, связанная с фильтром.
Запуск: python -m unittest test_fresh_filter -v
"""
import contextlib
import datetime
import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import re
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import localclient
import vitrina_gen
import webapp

HOUR = 3600
NOW = datetime.datetime(2026, 12, 17, 4, 0, tzinfo=datetime.timezone.utc)
LOTS = (
    # url, вердикт, давность обнаружения в часах (None — даты нет), город
    ("https://example/fresh/", 1, 1, "Одинцово"),
    ("https://example/day/", 1, 30, "Одинцово"),
    ("https://example/old/", 1, 72, "Одинцово"),
    ("https://example/ancient/", 1, 40 * 24, "Химки"),
    ("https://example/nodate/", 1, None, "Химки"),
    ("https://example/agent-fresh/", 2, 2, "Одинцово"),
    ("https://example/agent-old/", 2, 96, "Одинцово"),
)


def when(hours_ago):
    if hours_ago is None:
        return None
    return (NOW - datetime.timedelta(hours=hours_ago)).isoformat()


def make_db(path, real_now=False):
    """База с лотами LOTS. real_now: даты считаются от настоящего момента —
    так тесты через HTTP и витрину (там своё «сейчас» внутри) не зависят от
    даты запуска."""
    base = datetime.datetime.now(datetime.timezone.utc) if real_now else NOW
    conn = sqlite3.connect(path)
    db_schema.ensure(conn)
    for url, verdict, hours_ago, city in LOTS:
        detected = None if hours_ago is None else (
            base - datetime.timedelta(hours=hours_ago)).isoformat()
        conn.execute(
            "INSERT INTO listings (url, city, price, rooms, verdict, "
            "verdict_rules, detected_at) VALUES (?,?,?,?,?,?,?)",
            (url, city, 5_000_000 + len(url), "2", verdict, "x", detected))
    conn.commit()
    conn.close()


def urls(result):
    return sorted(item["url"] for item in result["items"])


FRESH = ["https://example/day/", "https://example/fresh/"]
EVERYTHING = sorted(url for url, verdict, _, _ in LOTS if verdict == 1)


class SearchFilterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fresh_")
        self.db = os.path.join(self.tmp, "listings.db")
        make_db(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_search_window(self):
        # окно 48 часов: свежий и вчерашний; старый, древний и без даты — нет
        self.assertEqual(urls(webapp.search(self.db, fresh_hours=48,
                                            now=NOW.timestamp())), FRESH)
        self.assertEqual(urls(webapp.search(self.db, fresh_hours=24,
                                            now=NOW.timestamp())),
                         ["https://example/fresh/"])
        # без окна — вся база (так работает Mini App и /api/search без fresh)
        self.assertEqual(urls(webapp.search(self.db, now=NOW.timestamp())),
                         EVERYTHING)
        self.assertIsNone(webapp.search(self.db)["fresh_hours"])
        self.assertEqual(webapp.search(self.db, fresh_hours=48)["fresh_hours"],
                         48)
        # окно не мешает остальным фильтрам
        self.assertEqual(urls(webapp.search(
            self.db, city="Химки", fresh_hours=48, now=NOW.timestamp())), [])
        self.assertEqual(urls(webapp.search(
            self.db, city="Одинцово", rooms="2", fresh_hours=48,
            sort="price_desc", now=NOW.timestamp())), FRESH)

    def test_fresh_value_parsing(self):
        for value, expected in ((None, 48), ("", 48), ("48", 48), ("168", 168),
                                ("all", 0), ("abc", 48), ("0", 48),
                                ("99999999", 48), (720, 720)):
            self.assertEqual(webapp.fresh_hours_of(value), expected, value)

    def test_cutoff_and_last_detected(self):
        self.assertEqual(webapp.fresh_cutoff(48, NOW.timestamp()),
                         "2026-12-15T04:00:00+00:00")
        self.assertEqual(webapp.newest_detected(self.db),
                         when(1))
        self.assertEqual(webapp.newest_detected(self.db, "Химки"), when(40 * 24))
        self.assertIsNone(webapp.newest_detected(self.db, "Нет такого"))

    def test_empty_state_follows_the_filter(self):
        state = webapp.empty_state(self.db, "Химки", None, "price_asc", 20, 48,
                                   now=NOW.timestamp())
        self.assertIn("За последние 48 часов новых собственников в городе "
                      "Химки нет.", state)
        self.assertIn("Последний собственник обнаружен: 07.11 07:00 МСК "
                      "(40 суток назад).", state)
        # ссылки расширяют окно и сохраняют город
        self.assertIn("city=%D0%A5%D0%B8%D0%BC%D0%BA%D0%B8", state)
        self.assertIn("fresh=168\">за 7 суток</a>", state)
        self.assertIn("fresh=720\">за 30 суток</a>", state)
        self.assertIn("fresh=all\">за всё время</a>", state)
        # широкое окно — только «за всё время»; без окна — как раньше
        wide = webapp.empty_state(self.db, None, None, "price_asc", 20, 720,
                                  now=NOW.timestamp())
        self.assertIn("За последние 30 суток", wide)
        self.assertNotIn("за 7 суток", wide)
        self.assertEqual(webapp.empty_state(self.db, None, None, "price_asc",
                                            20, 0),
                         '<p class="muted">Ничего не найдено. Измените '
                         'фильтры.</p>')
        # ни одного лота по условиям — честно, без выдуманной даты
        nothing = webapp.empty_state(self.db, "Нет такого", None, "price_asc",
                                     20, 48, now=NOW.timestamp())
        self.assertIn("По этим условиям в базе нет ни одного собственника.",
                      nothing)


class ShowcaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fresh_showcase_")
        self.db = os.path.join(self.tmp, "listings.db")
        make_db(self.db, real_now=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_showcase_keeps_only_fresh(self):
        conn = sqlite3.connect(self.db)
        try:
            owners, agents = vitrina_gen.pick_lots(conn)
        finally:
            conn.close()
        self.assertEqual([row[0] for row in owners], FRESH[::-1])
        self.assertEqual([row[0] for row in agents],
                         ["https://example/agent-fresh/"])
        # окно шире — больше лотов (за 45 суток виден и сорокадневной
        # давности; лот без даты не виден ни в каком окне)
        conn = sqlite3.connect(self.db)
        try:
            owners, _ = vitrina_gen.pick_lots(
                conn, vitrina_gen.fresh_cutoff(24 * 45, NOW))
        finally:
            conn.close()
        self.assertEqual(sorted(row[0] for row in owners),
                         sorted(FRESH + ["https://example/old/",
                                         "https://example/ancient/"]))

    def test_fresh_only_checks_real_time(self):
        cutoff = vitrina_gen.fresh_cutoff(48, NOW)
        rows = [("https://example/a/", "Одинцово", "т", 1, "2", 54.0, None, 1,
                 0, None, None, "yandex", "17.12.2026 03:00", None),
                ("https://example/b/", "Одинцово", "т", 1, "2", 54.0, None, 1,
                 0, None, None, "yandex", when(3), None),
                ("https://example/c/", "Одинцово", "т", 1, "2", 54.0, None, 1,
                 0, None, None, "yandex", None, None)]
        # непривычный формат даты не даёт пролезть старому лоту; без даты — мимо
        self.assertEqual([row[0] for row in vitrina_gen.fresh_only(rows, cutoff)],
                         ["https://example/b/"])

    def test_empty_block_is_tied_to_the_filter(self):
        owners = vitrina_gen.empty_block("собственников", when(3))
        self.assertIn("За последние 48 часов новых собственников нет.", owners)
        self.assertIn("Последний собственник обнаружен: 17.12 04:00 МСК.",
                      owners)
        self.assertIn('href="https://techspendaudit.com/?fresh=all"', owners)
        agents = vitrina_gen.empty_block("лотов через агентов")
        self.assertIn("За последние 48 часов новых лотов через агентов нет.",
                      agents)
        self.assertNotIn("techspendaudit.com", agents)

    def test_main_writes_stub_when_nothing_is_fresh(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM listings")
        conn.execute(
            "INSERT INTO listings (url, city, price, rooms, verdict, "
            "verdict_rules, detected_at) VALUES (?,?,?,?,?,?,?)",
            ("https://example/gone/", "Одинцово", 6_000_000, "2", 1, "x",
             when(9 * 24)))
        conn.commit()
        conn.close()
        out = pathlib.Path(self.tmp, "index.html")
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(vitrina_gen.main(["--db", self.db, "--out",
                                               str(out)]), 0)
        page = out.read_text(encoding="utf-8")
        self.assertIn("собственников=0", log.getvalue())
        self.assertNotIn("https://example/gone/", page)
        self.assertIn("За последние 48 часов новых собственников нет.", page)
        self.assertRegex(page, "Последний собственник обнаружен: "
                              r"\d\d\.\d\d \d\d:\d\d МСК")
        self.assertIn("за последние 48 часов", page)      # шапка

    def test_main_shows_fresh_cards_only(self):
        out = pathlib.Path(self.tmp, "index.html")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vitrina_gen.main(["--db", self.db, "--out",
                                               str(out)]), 0)
        page = out.read_text(encoding="utf-8")
        self.assertIn("https://example/fresh/", page)
        self.assertNotIn("https://example/old/", page)
        self.assertNotIn("https://example/agent-old/", page)
        self.assertIn("https://example/agent-fresh/", page)


class PageCase(unittest.TestCase):
    """Свой сервер на 127.0.0.1: страница по умолчанию — за 48 часов."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="fresh_http_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        make_db(cls.db, real_now=True)
        cls.saved_db = webapp.Handler.db_path
        cls.saved_app = webapp.Handler._app
        webapp.Handler.db_path = cls.db
        webapp.Handler._app = None
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        webapp.Handler.db_path = cls.saved_db
        webapp.Handler._app = cls.saved_app
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def page(self, query=""):
        reply = localclient.request(self.port, "/%s" % query)
        self.assertEqual(reply.status, 200)
        return reply.text()

    def api(self, query=""):
        return localclient.request(self.port, "/api/search%s" % query)

    def test_page_defaults_to_48_hours(self):
        page = self.page()
        self.assertIn("https://example/fresh/", page)
        self.assertIn("https://example/day/", page)
        for hidden in ("https://example/old/", "https://example/ancient/",
                       "https://example/nodate/"):
            self.assertNotIn(hidden, page, hidden)
        self.assertIn('<option value="48" selected>за 48 часов</option>', page)
        self.assertIn("Свежесть: за последние 48 часов.", page)

    def test_page_wider_windows(self):
        page = self.page("?fresh=168")
        self.assertIn("https://example/old/", page)
        self.assertNotIn("https://example/ancient/", page)
        self.assertIn('<option value="168" selected>', page)
        self.assertIn("Свежесть: за последние 7 суток.", page)
        page = self.page("?fresh=all")
        for url, verdict, _, _ in LOTS:
            if verdict == 1:
                self.assertIn(url, page, url)
        self.assertIn('<option value="all" selected>', page)
        # мусор в параметре — окно по умолчанию
        self.assertNotIn("https://example/old/", self.page("?fresh=abc"))

    def test_page_stub_when_window_is_empty(self):
        page = self.page("?city=%D0%A5%D0%B8%D0%BC%D0%BA%D0%B8")
        self.assertIn("Найдено: 0 (за последние 48 часов).", page)
        self.assertIn("За последние 48 часов новых собственников в городе "
                      "Химки нет.", page)
        self.assertIn("Последний собственник обнаружен:", page)
        self.assertIn("(40 суток назад)", page)
        self.assertIn("fresh=all\">за всё время</a>", page)
        self.assertNotIn("Ничего не найдено", page)
        self.assertNotIn("https://example/ancient/", page)

    def test_api_fresh_parameter(self):
        self.assertEqual(self.api("?fresh=48").json()["total"], 2)
        self.assertEqual(self.api("?fresh=48").json()["fresh_hours"], 48)
        self.assertEqual(self.api("?fresh=all").json()["total"], 5)
        self.assertEqual(self.api("").json()["total"], 5)      # как раньше
        self.assertIsNone(self.api("").json()["fresh_hours"])
        reply = self.api("?fresh=abc")
        self.assertEqual(reply.status, 400)
        self.assertIn("fresh", json.loads(reply.text())["error"])
        self.assertEqual(self.api("?fresh=99999999").status, 400)


if __name__ == "__main__":
    unittest.main()
