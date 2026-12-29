# -*- coding: utf-8 -*-
"""Лента новых собственников /live (24.12.2026, блок 3 «Скорость»).

Вкладки по возрасту лота, индикатор чистоты, кнопка «Позвонить», вход по
коду доступа, долгий опрос /api/live. Всё офлайн, база и журнал доступа —
во временном каталоге.

Запуск: python -m unittest test_livefeed"""
import datetime
import http.client
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123456:TEST-NOT-A-REAL-TOKEN")

import access
import db_schema
import livefeed
import localclient
import miniapp
import scoring
import webapp

CODE = "LIVE-CODE"
NOW = datetime.datetime(2026, 12, 24, 0, 30, tzinfo=datetime.timezone.utc)
SHARED = "+79990000001"


def insert(conn, url, hours_ago, city="Одинцово", phone=None, now=NOW, **extra):
    """Строка listings: собственник, опубликованный hours_ago назад."""
    stamp = (now - datetime.timedelta(hours=hours_ago)).isoformat()
    row = dict(city=city, price=5_000_000, rooms=2, total_area=50.0,
               floor_number=3, floors_count=9, address="ул. Можайская, 7",
               phone=phone, published_at=stamp, detected_at=stamp,
               last_seen=stamp, is_by_homeowner=1, is_owner=1,
               description_short="Продаю квартиру", source="cian", verdict=1)
    row.update(extra)
    columns = ",".join(row)
    conn.execute("INSERT INTO listings (%s, url) VALUES (%s, ?)"
                 % (columns, ",".join("?" * len(row))),
                 tuple(row.values()) + (url,))
    conn.commit()
    return url


def lot(number):
    return "https://www.cian.ru/sale/flat/%d/" % number


class FeedCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="live_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        self.addCleanup(conn.close)
        self.conn = conn
        scoring_reset()
        self.addCleanup(scoring_reset)
        self.fresh = insert(conn, lot(1), 0.5, phone="+79990000002")
        self.stale = insert(conn, lot(2), 30, phone="+79990000003")
        self.old = insert(conn, lot(3), 100, phone="+79990000004")
        self.other = insert(conn, lot(4), 100, city="Химки", phone="+79990000005")

    def build(self, tab="new", city="Одинцово"):
        return livefeed.build(self.db, tab=tab, city=city,
                              now=NOW.timestamp())

    def test_tabs_by_age_of_the_listing(self):
        # до 24 часов — новые; сутки-трое — архив; 3–10 суток — вторая волна
        feed = self.build()
        self.assertEqual(feed["counts"], {"new": 1, "archive": 1, "wave": 1})
        self.assertEqual([item["url"] for item in feed["items"]], [self.fresh])
        archive = self.build("archive")["items"][0]
        self.assertEqual(archive["quality"]["label"], "вероятно занят (Этажи)")
        wave = self.build("wave")["items"][0]
        self.assertEqual(wave["url"], self.old)
        self.assertEqual(wave["quality"]["status"], "check")
        self.assertIn("вторая волна", wave["quality"]["reason"])

    def test_city_and_newest_first(self):
        wave = self.build("wave", city="Химки")["items"]
        self.assertEqual([item["url"] for item in wave], [self.other])
        insert(self.conn, lot(5), 0.1, phone="+79990000006")
        insert(self.conn, lot(6), 5, phone="+79990000007")
        self.assertEqual([item["url"] for item in self.build()["items"]],
                         [lot(5), self.fresh, lot(6)])

    def test_agents_and_lots_without_price_stay_out(self):
        insert(self.conn, lot(7), 1, verdict=2, phone="+79990000008")
        insert(self.conn, lot(8), 1, price=None, phone="+79990000009")
        self.assertEqual(self.build()["counts"]["new"], 1)

    def test_lots_older_than_ten_days_are_not_in_the_feed(self):
        insert(self.conn, lot(9), 250, phone="+79990000010")
        self.assertEqual(self.build("wave")["total"], 1)

    def test_missing_publication_date_falls_back_to_detection(self):
        stamp = (NOW - datetime.timedelta(hours=2)).isoformat()
        url = insert(self.conn, lot(10), 0, phone="+79990000011",
                     published_at=None, detected_at=stamp, last_seen=stamp)
        item = [item for item in self.build()["items"] if item["url"] == url]
        self.assertEqual(len(item), 1)
        self.assertIsNone(item[0]["latency_min"])

    def test_moscow_offset_dates_are_placed_by_real_time(self):
        stamp = (NOW - datetime.timedelta(hours=1)).astimezone(
            datetime.timezone(datetime.timedelta(hours=3))).isoformat()
        insert(self.conn, lot(11), 0, phone="+79990000012", published_at=stamp,
               detected_at=stamp, last_seen=stamp)
        self.assertIn(lot(11), [item["url"] for item in self.build()["items"]])

    def test_shared_phone_is_a_doubt_and_of_three_is_busy(self):
        insert(self.conn, lot(12), 2, city="Химки", phone=SHARED)
        busy = insert(self.conn, lot(14), 2, phone=SHARED)
        item = [item for item in self.build()["items"] if item["url"] == busy][0]
        self.assertEqual((item["quality"]["status"], item["quality"]["signals"]),
                         ("check", ["phone_shared"]))
        self.assertIn("ещё в 1 объявлении", item["quality"]["reason"])
        insert(self.conn, lot(13), 2, city="Химки", phone=SHARED)
        insert(self.conn, lot(20), 2, city="Химки", phone=SHARED)
        item = [item for item in self.build()["items"] if item["url"] == busy][0]
        self.assertEqual((item["quality"]["status"], item["quality"]["label"]),
                         ("busy", "вероятно занят"))
        self.assertIn("ещё в 3 объявлениях", item["quality"]["reason"])

    def test_platform_agent_mark_is_busy_at_once(self):
        marked = insert(self.conn, lot(15), 1, phone="+79990000016",
                        is_by_homeowner=0)
        item = [item for item in self.build()["items"] if item["url"] == marked][0]
        self.assertEqual(item["quality"]["reason"], "метка агентства на площадке")

    def test_fresh_lot_with_unique_phone_is_clean(self):
        item = self.build()["items"][0]
        self.assertEqual(item["quality"]["status"], "clean")
        self.assertEqual(item["quality"]["signals"], ["fresh", "phone_unique",
                                                      "owner_mark"])

    def test_lot_without_phone_is_to_check_and_has_no_call_button(self):
        url = insert(self.conn, lot(16), 1, phone=None)
        feed = self.build()
        item = [item for item in feed["items"] if item["url"] == url][0]
        self.assertEqual(item["quality"]["status"], "check")
        self.assertEqual(item["tel"], "")
        self.assertIn("телефона нет в объявлении", feed["cards_html"])

    def test_window_query_walks_the_index_not_the_table(self):
        plan = " ".join(row[3] for row in self.conn.execute(
            "EXPLAIN QUERY PLAN " + livefeed.WINDOW_SQL, ("Одинцово", "2026-12-14")))
        self.assertIn("idx_listings_city_age", plan)

    def test_version_follows_new_rows(self):
        before = livefeed.version(self.db)
        insert(self.conn, lot(17), 1, phone="+79990000018")
        self.assertGreater(livefeed.version(self.db), before)

    def test_address_is_shortened_to_the_street(self):
        self.assertEqual(livefeed.short_address(
            "Россия, Московская область, Одинцово, Северная улица, 5к4", "Одинцово"),
            "Северная улица, 5к4")
        self.assertEqual(livefeed.short_address("Химки, ул. Ленина, 3", "Химки"),
                         "ул. Ленина, 3")
        self.assertEqual(livefeed.short_address("ул. Молодёжная, 8", "Одинцово"),
                         "ул. Молодёжная, 8")
        self.assertEqual(livefeed.short_address(None, "Одинцово"), "")

    def test_tel_link_keeps_plus_seven_and_digits(self):
        self.assertEqual(livefeed.tel_href("+79991234567"), "tel:+79991234567")
        self.assertEqual(livefeed.tel_href("8 (999) 123-45-67"), "tel:+79991234567")
        self.assertEqual(livefeed.tel_href("9991234567"), "tel:+79991234567")
        self.assertEqual(livefeed.tel_href(""), "")

    def test_page_has_tabs_call_button_and_escaped_text(self):
        insert(self.conn, lot(18), 1, phone="+79990000019",
               address="<script>alert(1)</script>")
        feed = self.build()
        page = livefeed.render_page(feed)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertIn("\\u003cscript>alert(1)\\u003c/script>", page)
        for needle in ('href="tel:+79990000002"', "Позвонить",
                       'data-tab="archive"', "/live?tab=archive", "Вторая волна",
                       "этаж 3 из 9",
                       "Свежие собственники — Одинцово", "Объявление на ЦИАН"):
            self.assertIn(needle, page)
        self.assertIn('action="/live"', livefeed.render_login())
        self.assertIn("код не подошёл", livefeed.render_login("код не подошёл"))

    def test_empty_feed_explains_itself(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM listings")
        conn.commit()
        page = livefeed.render_page(self.build())
        self.assertIn("Новых собственников нет", page)
        self.assertIn("обновится сама", page)

    def test_score_in_the_card(self):
        item = self.build()["items"][0]
        self.assertGreaterEqual(item["score"]["points"], 50)
        self.assertIn('class="score', self.build()["cards_html"])


def scoring_reset():
    scoring.reset_cache()


class HttpCase(unittest.TestCase):
    """Сервер: вход по коду доступа, страница и долгий опрос."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="live_http_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        # сервер считает возраст лота по настоящим часам — дата фикстуры идёт
        # вместе с ними, иначе тест стареет с календарём (умер 29.12.2026)
        cls.now = datetime.datetime.now(datetime.timezone.utc)
        conn = sqlite3.connect(cls.db)
        db_schema.ensure(conn)
        cls.url = insert(conn, lot(1), 0.5, phone="+79990000002", now=cls.now)
        conn.close()
        cls.old_access = (access.DB_PATH, os.environ.get("ACCESS_LOG"))
        access.DB_PATH = os.path.join(cls.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(cls.tmp, "access_log.txt")
        webapp.Handler.db_path = cls.db
        webapp.Handler._app = miniapp.App(
            cls.db, free_code=CODE, bot_token=os.environ["BOT_TOKEN"])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.cookie = cls.login()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        webapp.Handler._app = None
        access.DB_PATH, log_path = cls.old_access
        if log_path is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = log_path
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def form(cls, path, fields):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        try:
            body = urllib.parse.urlencode(fields).encode("utf-8")
            conn.request("POST", path, body=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            response = conn.getresponse()
            data = response.read()
            return response.status, data.decode("utf-8"), response.getheader("Set-Cookie")
        finally:
            conn.close()

    @classmethod
    def login(cls, code=CODE):
        status, _, cookie = cls.form("/live", {"code": code})
        assert status == 303, status
        return cookie.split(";")[0]

    def get(self, path, auth=True, timeout=10):
        headers = {"Cookie": self.cookie} if auth else {}
        return localclient.request(self.port, path, headers=headers, timeout=timeout)

    def test_page_and_api_need_the_code(self):
        page = self.get("/live", auth=False)
        self.assertEqual(page.status, 401)
        self.assertIn('action="/live"', page.text())
        api = self.get("/api/live", auth=False)
        self.assertEqual(api.status, 401)
        self.assertIn("код доступа", api.json()["error"])

    def test_wrong_code_is_not_let_in(self):
        status, body, cookie = self.form("/live", {"code": "not-the-code"})
        self.assertEqual((status, cookie), (403, None))
        self.assertIn("код не подошёл", body)

    def test_page_shows_the_lot_with_a_call_button(self):
        page = self.get("/live")
        self.assertEqual(page.status, 200)
        text = page.text()
        self.assertIn('href="tel:+79990000002"', text)
        self.assertIn("Позвонить", text)
        self.assertIn('class="lot q-clean"', text)
        self.assertIn("no-store", str(page.headers.get("Cache-Control")))

    def test_api_returns_cards_and_version(self):
        feed = self.get("/api/live?tab=new").json()
        self.assertEqual([item["url"] for item in feed["items"]], [self.url])
        self.assertIn('class="call"', feed["cards_html"])
        self.assertEqual(feed["version"], livefeed.version(self.db))
        self.assertEqual(feed["tabs"][1]["label"], "Архив: вероятно занят (Этажи)")

    def test_bad_tab_and_city_fall_back_to_defaults(self):
        feed = self.get("/api/live?tab=nothing&city=").json()
        self.assertEqual((feed["tab"], feed["city"]), ("new", "Одинцово"))

    def test_long_poll_returns_as_soon_as_a_row_appears(self):
        since = livefeed.version(self.db)

        def add_later():
            time.sleep(0.6)
            conn = sqlite3.connect(self.db)
            try:
                insert(conn, lot(2), 0.2, phone="+79990000003", now=self.now)
            finally:
                conn.close()
        with mock.patch.object(livefeed, "POLL_TICK", 0.05), \
                mock.patch.object(livefeed, "LONG_POLL_SEC", 6.0):
            worker = threading.Thread(target=add_later, daemon=True)
            started = time.time()
            worker.start()
            feed = self.get("/api/live?since=%d" % since, timeout=15).json()
            spent = time.time() - started
        worker.join(5)
        self.assertLess(spent, 4.0)
        self.assertEqual(len(feed["items"]), 2)

    def test_long_poll_ends_when_nothing_changes(self):
        since = livefeed.version(self.db)
        with mock.patch.object(livefeed, "POLL_TICK", 0.05), \
                mock.patch.object(livefeed, "LONG_POLL_SEC", 0.4):
            started = time.time()
            feed = self.get("/api/live?since=%d" % since, timeout=10).json()
            spent = time.time() - started
        self.assertGreaterEqual(spent, 0.35)
        self.assertLess(spent, 4.0)
        self.assertEqual(feed["version"], since)

    def test_since_omitted_answers_at_once(self):
        started = time.time()
        with mock.patch.object(livefeed, "LONG_POLL_SEC", 30.0):
            self.get("/api/live?since=oops", timeout=5)
        self.assertLess(time.time() - started, 3.0)


if __name__ == "__main__":
    unittest.main()
