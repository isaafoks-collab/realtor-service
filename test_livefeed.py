# -*- coding: utf-8 -*-
"""Лента новых собственников /live (24.12.2026, блок 3 «Скорость»).

Вкладки по возрасту лота, индикатор чистоты, кнопка «Позвонить», вход по
коду доступа, долгий опрос /api/live. Всё офлайн, база и журнал доступа —
во временном каталоге.

Запуск: python -m unittest test_livefeed"""
import datetime
import http.client
import json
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
import rosreestr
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


# --- «Проверить объект» (блок 4.3 и 4.5): карточка Росреестра в лоте -----------

FLAT_OPTIONS = {"area": 83.7, "cad_number": "50:20:0070227:11136", "cost_value": 8730135.99,
                "cost_index": 104302.7, "common_data_status": "Учтенный",
                "floor": ["11/Этаж"], "params_type": "Квартира", "purpose": "Жилое",
                "ownership_type": "Частная", "parent_cad_number": "50:20:0070227:10894",
                "registration_date": "2016-11-03T00:00:00Z", "cancel_date": None,
                "readable_address": "Московская область, г. Одинцово, ул. Триумфальная, д. 10, кв. 50"}
FLAT_CARD = rosreestr.parse_premise(FLAT_OPTIONS)
HOUSE_CARD = {"kind": "building", "cadnum": "50:20:0070227:10894", "floors": "19",
              "year": "2016", "materials": "Смешанные", "purpose": "Многоквартирный дом",
              "cost_value": 2909417285.99, "cost_index": 101343.41, "address": "д. 10"}
CHECKED = "2026-12-29T19:10:00+00:00"


def checked(premise=FLAT_CARD, building=HOUSE_CARD, declared=83.7, floor=11, note=""):
    return {"premise": premise, "building": building, "candidates": [], "source": "nspd",
            "note": note, "checked_at": CHECKED,
            "area": rosreestr.area_check(declared, (premise or {}).get("area")),
            "floor": rosreestr.compare(floor, rosreestr.floor_of((premise or {}).get("floor")))}


class ObjectCardCase(unittest.TestCase):
    def test_card_has_the_button_and_a_slot_for_the_panel(self):
        item = {"url": "https://www.cian.ru/sale/flat/1/", "total_area": 50, "price": 5e6,
                "rooms": "2-комн.", "source": "cian", "tel": "", "quality": {
                    "status": "clean", "label": "чистый", "reason": "телефон уникален"},
                "score": {"price_m2": 100000, "freshness": 10, "price": 10, "offer": 10,
                          "penalty": 0, "label": "горячий", "points": 80},
                "price_drop": None, "latency_min": None, "published_msk": "", "age_hours": 2,
                "seen_ago": "только что", "address": "ул. Можайская, 7", "floor_number": 3,
                "floors_count": 9, "description_short": ""}
        page = livefeed.card_html(item)
        self.assertIn('<button type="button" class="objcheck">Проверить объект</button>', page)
        self.assertIn('<div class="object-slot"></div>', page)
        self.assertIn("'/api/object-check'", livefeed.LIVE_SCRIPT)
        self.assertIn("restoreChecks()", livefeed.LIVE_SCRIPT)
        self.assertIn(".object .flag", livefeed.LIVE_STYLE)

    def test_panel_shows_data_flags_and_the_honest_line(self):
        page = livefeed.object_card_html(checked(declared=50.0, floor=3))
        self.assertIn("50:20:0070227:11136", page)
        self.assertIn("83.7 м²", page)
        self.assertIn("8 730 136 ₽", page)
        self.assertIn("Несовпадение площади: в объявлении 50 м², по ЕГРН 83.7 м² (+33.7 м²)", page)
        self.assertIn("Этаж не совпадает: в объявлении 3, по ЕГРН 11", page)
        self.assertIn("Дом, кадастровый №</dt><dd>50:20:0070227:10894", page)
        self.assertIn("19 эт., 2016 г., Смешанные, Многоквартирный дом", page)
        self.assertIn("29.12 22:10 МСК", page)
        self.assertIn("только в выписке ЕГРН", page)
        self.assertIn("Домклик", page)
        self.assertNotIn("Несовпадение площади", livefeed.object_card_html(checked()))

    def test_panel_escapes_service_text(self):
        bad = dict(FLAT_CARD, cadnum="<script>x</script>", status="<b>&")
        page = livefeed.object_card_html(checked(premise=bad, note="<img src=x onerror=1>"))
        self.assertNotIn("<script>", page)
        self.assertNotIn("<img", page)
        self.assertNotIn("<b>&", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("&lt;img src=x onerror=1&gt;", page)

    def test_panel_without_premise(self):
        numbers = livefeed.object_card_html({"premise": None, "building": None, "source": "lk",
                                             "note": "НСПД не нашёл квартиру 51 по этому адресу",
                                             "checked_at": CHECKED, "area": {"status": "unknown"},
                                             "candidates": [{"cadnum": "50:20:0070227:1"},
                                                            {"cadnum": "<i>"}]})
        self.assertIn("Кадастровые номера по этому адресу", numbers)
        self.assertIn("<li>50:20:0070227:1</li>", numbers)
        self.assertIn("&lt;i&gt;", numbers)
        empty = livefeed.object_card_html({"premise": None, "building": None, "candidates": [],
                                           "checked_at": CHECKED, "note": ""})
        self.assertIn("Росреестр не нашёл объект по этому адресу", empty)
        house_only = livefeed.object_card_html(checked(premise=None))
        self.assertIn("Дом, кадастровый №", house_only)
        self.assertNotIn("Площадь по ЕГРН", house_only)
        self.assertNotIn("flag", house_only)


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

    def post_json(self, path, payload, auth=True, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Cookie"] = self.cookie
            conn.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                         headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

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

    # --- «Проверить объект»: адрес и площадь лота — из базы, данные — из
    # Росреестра (здесь — подменённого), ответ рендерит сервер

    def object_services(self, calls):
        def nspd(query):
            calls.append(query)
            if query.endswith(", кв. 50"):
                return [{"category": 37163, "options": FLAT_OPTIONS}]
            if query == HOUSE_CARD["cadnum"] or query.endswith("ул. Можайская, 7"):
                return [{"category": 36369, "options": {
                    "cad_num": HOUSE_CARD["cadnum"], "floors": "19", "year_commisioning": "2016",
                    "materials": "Смешанные", "purpose": "Многоквартирный дом",
                    "cost_value": 2909417285.99}}]
            return []

        return nspd, mock.Mock(return_value=[])

    def test_object_check_needs_the_code_and_a_known_lot(self):
        status, body = self.post_json("/api/object-check", {"url": self.url}, auth=False)
        self.assertEqual((status, body), (401, {"error": "нужен код доступа"}))
        status, body = self.post_json("/api/object-check", {"url": lot(777), "flat": "50"})
        self.assertEqual(status, 404)
        self.assertIn("не найден", body["error"])
        status, body = self.post_json("/api/object-check", {"url": "", "flat": "50"})
        self.assertEqual(status, 422)

    def test_object_check_returns_the_card_and_caches_it(self):
        calls = []
        nspd, lk = self.object_services(calls)
        with mock.patch.object(rosreestr, "nspd_features", nspd), \
                mock.patch.object(rosreestr, "lk_matches", lk):
            status, body = self.post_json("/api/object-check", {"url": self.url, "flat": "50"})
            self.assertEqual(status, 200)
            self.assertEqual(calls, ["Одинцово, ул. Можайская, 7, кв. 50", HOUSE_CARD["cadnum"]])
            self.assertIn("50:20:0070227:11136", body["html"])
            # в объявлении лота 50 м² и 3-й этаж — карточка показывает расхождение
            self.assertIn("Несовпадение площади", body["html"])
            self.assertIn("Этаж не совпадает", body["html"])
            self.assertEqual(body["result"]["area"]["status"], "mismatch")
            self.assertEqual(body["result"]["floor"]["status"], "mismatch")
            status, again = self.post_json("/api/object-check", {"url": self.url, "flat": "50"})
            self.assertEqual((status, again["html"]), (200, body["html"]))
            self.assertEqual(len(calls), 2)            # второй раз — из кэша
            status, _ = self.post_json(
                "/api/object-check", {"url": self.url, "flat": "50", "refresh": True})
            self.assertEqual((status, len(calls)), (200, 4))
            status, house = self.post_json("/api/object-check", {"url": self.url})
            self.assertEqual(status, 200)
            self.assertIn("Дом, кадастровый №", house["html"])
            self.assertNotIn("Площадь по ЕГРН", house["html"])
        lk.assert_not_called()

    def test_object_check_of_a_lot_without_address(self):
        conn = sqlite3.connect(self.db)
        try:
            insert(conn, lot(30), 1, phone="+79990000030", address="", now=self.now)
        finally:
            conn.close()
        status, body = self.post_json("/api/object-check", {"url": lot(30), "flat": "5"})
        self.assertEqual(status, 422)
        self.assertIn("нет адреса", body["error"])


if __name__ == "__main__":
    unittest.main()
