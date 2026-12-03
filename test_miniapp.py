# -*- coding: utf-8 -*-
"""Фаза 6: Mini App на webapp.py — доступ по коду, «Первый звонок», only verdict=1.

Настоящий HTTP-сервер во временном каталоге, без сети и Telegram.
Запуск: python -m unittest test_miniapp -v
"""
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import access
import db_schema
import miniapp
import webapp

CODE = "TEST-CODE-2026"
TOKEN = "123456:TEST-NOT-A-REAL-TOKEN"
OWNER = "https://www.cian.ru/sale/flat/owner/"
OWNER2 = "https://www.cian.ru/sale/flat/owner2/"
OWNER3 = "https://www.cian.ru/sale/flat/owner3/"
AGENT = "https://www.cian.ru/sale/flat/agent/"
UNKNOWN = "https://www.cian.ru/sale/flat/unknown/"


def signed_init_data(user, token, auth_date=None, **extra):
    """initData по схеме Telegram: подпись HMAC_SHA256(HMAC_SHA256("WebAppData", token))."""
    fields = {"auth_date": str(auth_date if auth_date is not None else int(time.time())),
              "query_id": "q1",
              "user": json.dumps(user, ensure_ascii=False)}
    fields.update({key: str(value) for key, value in extra.items()})
    data_check_string = "\n".join(
        "%s=%s" % item for item in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    sign = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields) + "&hash=" + sign


class MiniAppCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="miniapp_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        conn = sqlite3.connect(cls.db)
        db_schema.ensure(conn)
        rows = [
            (OWNER, "Одинцово", 8_500_000, "2", 54.0, "ул. Молодежная, 12",
             "+7 (916) 123-45-67", "cian", 1, "is_by_homeowner_true"),
            (OWNER2, "Одинцово", 12_000_000, "3", 80.0, "ул. Мира, 3",
             "+79160000002", "cian", 1, "is_by_homeowner_true"),
            (OWNER3, "Москва", 25_000_000, "4", 120.0, "ул. Тверская, 5",
             "+79160000005", "yandex", 1, "is_by_homeowner_true"),
            (AGENT, "Одинцово", 7_000_000, "1", 38.0, "ул. Агентская, 1",
             "+79160000003", "cian", 2, "author_type_agent"),
            (UNKNOWN, "Одинцово", 7_500_000, "1", 40.0, "ул. Неизвестная, 1",
             "+79160000004", "yandex", -1, "no_signals"),
        ]
        conn.executemany(
            "INSERT INTO listings (url, city, price, rooms, total_area, address, "
            "phone, source, verdict, verdict_rules) VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows)
        conn.commit()
        conn.close()

        cls.old_access_db = access.DB_PATH
        cls.old_access_log = os.environ.get("ACCESS_LOG")
        access.DB_PATH = os.path.join(cls.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(cls.tmp, "access_log.txt")

        webapp.Handler.db_path = cls.db
        webapp.Handler._app = miniapp.App(cls.db, free_code=CODE, bot_token=TOKEN)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        access.DB_PATH = cls.old_access_db
        if cls.old_access_log is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = cls.old_access_log
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # --- HTTP-помощники ------------------------------------------------------
    def get(self, path, cookie=None):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            headers={"Cookie": cookie} if cookie else {})
        return self._open(request)

    def post(self, path, payload, cookie=None):
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=body,
            headers=headers, method="POST")
        return self._open(request)

    @staticmethod
    def _open(request):
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            text = response.read().decode("utf-8")
            try:
                data = json.loads(text)
            except ValueError:
                data = text
            return response.status, data, response.headers.get("Set-Cookie")

    def login(self):
        status, body, cookie = self.post("/api/app/session", {"code": CODE})
        self.assertEqual(status, 200, body)
        return cookie.split(";")[0]

    def _connect(self):
        return sqlite3.connect(self.db)

    # --- страницы и доступ ---------------------------------------------------
    def test_app_page_is_served(self):
        status, page, _ = self.get("/app")
        self.assertEqual(status, 200)
        self.assertIn("Прямо", page)
        self.assertIn("'call_result'", page)
        self.assertIn('Итог звонка', page)
        self.assertIn("telegram-web-app.js", page)

    def test_data_requires_login(self):
        self.assertEqual(self.get("/api/app/lots")[0], 401)
        self.assertEqual(self.post("/api/app/call", {"url": OWNER})[0], 401)
        status, me, _ = self.get("/api/app/me")
        self.assertEqual((status, me["ok"]), (200, False))

    def test_wrong_code_is_rejected(self):
        status, body, cookie = self.post("/api/app/session", {"code": "NOPE"})
        self.assertEqual(status, 403)
        self.assertIsNone(cookie)

    def test_lots_are_only_confirmed_owners(self):
        cookie = self.login()
        status, body, _ = self.get("/api/app/lots?limit=50", cookie)
        self.assertEqual(status, 200)
        urls = [item["url"] for item in body["items"]]
        # OWNER2 к этому моменту мог быть исключён тестом «звонок — агент»:
        # тесты класса делят одну базу, поэтому ждём ровно то, что в ней сейчас.
        conn = self._connect()
        expected = sorted(row[0] for row in conn.execute(
            "SELECT url FROM listings WHERE verdict=1 AND price IS NOT NULL"))
        conn.close()
        self.assertEqual(sorted(urls), expected)
        self.assertIn(OWNER, urls)
        self.assertIn(OWNER3, urls)
        self.assertNotIn(AGENT, urls)
        self.assertNotIn(UNKNOWN, urls)
        self.assertEqual(body["total"], len(expected))
        self.assertIn("Одинцово", body["cities"])
        self.assertEqual(body["items"][0]["call"], None)
        self.assertTrue(all(item["phone"] for item in body["items"]))

    def test_lots_rejects_bad_rooms(self):
        cookie = self.login()
        self.assertEqual(self.get("/api/app/lots?rooms=abc", cookie)[0], 400)

    def test_logout_closes_session(self):
        cookie = self.login()
        status, _, drop = self.post("/api/app/logout", {}, cookie)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", drop)
        status, me, _ = self.get("/api/app/me", cookie)
        self.assertEqual(me["ok"], False)
        self.assertEqual(self.get("/api/app/lots", cookie)[0], 401)

    # --- «Первый звонок» -----------------------------------------------------
    def test_agent_call_removes_lot_for_everyone(self):
        """Звонок → «Агент»: verdict=2, лот исчез из подборки, инцидент в source_health."""
        cookie = self.login()
        other = self.login()
        self.assertIn(OWNER2, [item["url"] for item in
                               self.get("/api/app/lots?limit=50", cookie)[1]["items"]])

        status, body, _ = self.post("/api/app/call", {"url": OWNER2}, cookie)
        self.assertEqual((status, body["ok"]), (200, True))
        conn = self._connect()
        row = conn.execute("SELECT user_id, result FROM call_log WHERE listing_id=?",
                           (OWNER2,)).fetchone()
        conn.close()
        self.assertIsNone(row[1], "звонок начат, итога ещё нет")
        self.assertEqual(row[0][:4], "web-")

        status, body, _ = self.post(
            "/api/app/call_result", {"url": OWNER2, "result": "agent",
                                     "note": "ответило агентство"}, cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["marked"]["verdict"], 2)
        self.assertTrue(body["marked"]["changed"])
        self.assertEqual(body["stats"]["agent"], 1)

        conn = self._connect()
        verdict, rules = conn.execute(
            "SELECT verdict, verdict_rules FROM listings WHERE url=?",
            (OWNER2,)).fetchone()
        incident = conn.execute(
            "SELECT incident_count, last_incident FROM source_health "
            "WHERE source='cian'").fetchone()
        logged = conn.execute("SELECT result, note FROM call_log WHERE listing_id=?",
                              (OWNER2,)).fetchone()
        conn.close()
        self.assertEqual((verdict, rules), (2, "human_marked_agent"))
        self.assertEqual(incident[0], 1)
        self.assertIn(OWNER2, incident[1])
        self.assertIn("ответило агентство", incident[1])
        self.assertEqual(logged, ("agent", "ответило агентство"))

        for session_cookie in (cookie, other):
            urls = [item["url"] for item in
                    self.get("/api/app/lots?limit=50", session_cookie)[1]["items"]]
            self.assertNotIn(OWNER2, urls, "агент остался в чьей-то подборке")

    def test_call_on_lot_outside_output_is_rejected(self):
        cookie = self.login()
        self.assertEqual(self.post("/api/app/call", {"url": AGENT}, cookie)[0], 404)
        self.assertEqual(
            self.post("/api/app/call", {"url": "https://no/such/"}, cookie)[0], 404)

    def test_owner_and_no_answer_are_counted_and_lot_stays(self):
        cookie = self.login()
        self.post("/api/app/call", {"url": OWNER}, cookie)
        status, body, _ = self.post(
            "/api/app/call_result", {"url": OWNER, "result": "owner"}, cookie)
        self.assertEqual(status, 200, body)
        self.assertNotIn("marked", body)
        self.assertEqual(body["stats"]["owner"], 1)
        status, body, _ = self.get("/api/app/lots?limit=50", cookie)
        self.assertIn(OWNER, [item["url"] for item in body["items"]])
        self.assertEqual([item["call"] for item in body["items"]
                          if item["url"] == OWNER], ["owner"])
        conn = self._connect()
        self.assertEqual(conn.execute(
            "SELECT verdict FROM listings WHERE url=?", (OWNER,)).fetchone()[0], 1)
        conn.close()

        # Не дозвонились по второму лоту — итог пишется и без отметки «звонок начат».
        status, body, _ = self.post(
            "/api/app/call_result", {"url": UNKNOWN, "result": "no_answer"}, cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["stats"]["no_answer"], 1)

    def test_unknown_result_is_rejected(self):
        cookie = self.login()
        status, _, _ = self.post(
            "/api/app/call_result", {"url": OWNER, "result": "friend"}, cookie)
        self.assertEqual(status, 400)

    # --- Telegram ------------------------------------------------------------
    def test_init_data_signature(self):
        user = {"id": 4242, "first_name": "Анна"}
        good = signed_init_data(user, TOKEN)
        ok, data = miniapp.verify_init_data(good, TOKEN)
        self.assertTrue(ok, data)
        self.assertEqual(data["user"]["id"], 4242)
        self.assertFalse(miniapp.verify_init_data(good + "x", TOKEN)[0])
        self.assertFalse(miniapp.verify_init_data(good, TOKEN + "1")[0])
        self.assertEqual(miniapp.verify_init_data(good, TOKEN, now=time.time() + 3 * 86400),
                         (False, "stale"))
        self.assertEqual(miniapp.verify_init_data("", TOKEN), (False, "no_init_data"))
        self.assertEqual(miniapp.verify_init_data("user=%7B%7D", TOKEN),
                         (False, "no_hash"))

    def test_telegram_login_needs_code_once(self):
        user = {"id": 555001, "first_name": "Олег", "last_name": "Риэлтор"}
        init = signed_init_data(user, TOKEN)
        status, body, cookie = self.post("/api/app/session", {"initData": init})
        self.assertEqual(status, 403)
        self.assertTrue(body["need_code"])

        status, body, cookie = self.post(
            "/api/app/session", {"initData": init, "code": " " + CODE.lower()})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["granted"])
        self.assertEqual(body["session"]["user_id"], "555001")
        self.assertTrue(body["session"]["telegram"])
        self.assertTrue(access.has_access(555001))
        self.assertIn(OWNER, [item["url"] for item in
                              self.get("/api/app/lots", cookie.split(";")[0])[1]["items"]])

        # Второй вход — по одной подписи: вечный доступ уже выдан.
        status, body, _ = self.post("/api/app/session", {"initData": init})
        self.assertEqual(status, 200, body)
        self.assertNotIn("granted", body)

    def test_telegram_forged_signature_is_rejected(self):
        forged = signed_init_data({"id": 1}, "000:ANOTHER-TOKEN")
        status, _, cookie = self.post("/api/app/session", {"initData": forged})
        self.assertEqual(status, 403)
        self.assertIsNone(cookie)
        self.assertFalse(access.has_access(1))


class SessionExpiryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="miniapp_exp_")
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        conn.close()
        #access — тоже во временном каталоге: тесты не трогают access.db проекта.
        self.old_access_db, self.old_access_log = access.DB_PATH, os.environ.get("ACCESS_LOG")
        access.DB_PATH = os.path.join(self.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(self.tmp, "access_log.txt")

    def tearDown(self):
        access.DB_PATH = self.old_access_db
        if self.old_access_log is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = self.old_access_log
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_expired_session_is_dropped(self):
        clock = [1000.0]
        app = miniapp.App(self.db, free_code=CODE, bot_token=TOKEN,
                          clock=lambda: clock[0])
        _, _, cookie = app.login({"code": CODE}, "127.0.0.1")
        token = cookie.split(";")[0].split("=", 1)[1]
        header = "%s=%s" % (miniapp.COOKIE, token)
        self.assertIsNotNone(app.session_from_cookie(header))
        clock[0] += miniapp.SESSION_TTL + 1
        self.assertIsNone(app.session_from_cookie(header))

    def test_brute_force_is_throttled_per_address(self):
        clock = [1000.0]
        app = miniapp.App(self.db, free_code=CODE, clock=lambda: clock[0])
        statuses = [app.login({"code": "bad%d" % number}, "10.0.0.1")[0]
                    for number in range(miniapp.MAX_FAILS)]
        self.assertEqual(set(statuses), {403})
        # Исчерпан лимит — верный код с этого адреса тоже не принимается.
        self.assertEqual(app.login({"code": CODE}, "10.0.0.1")[0], 429)
        # Другой адрес не пострадал.
        self.assertEqual(app.login({"code": CODE}, "10.0.0.2")[0], 200)
        # Через окно лимит снимается.
        clock[0] += miniapp.FAIL_WINDOW + 1
        self.assertEqual(app.login({"code": CODE}, "10.0.0.1")[0], 200)

    def test_telegram_first_open_is_not_a_failed_attempt(self):
        """Открыл приложение без кода — это не неверный код; лимит не тратится."""
        app = miniapp.App(self.db, free_code=CODE, bot_token=TOKEN)
        init = signed_init_data({"id": 77, "first_name": "Яна"}, TOKEN)
        for _ in range(miniapp.MAX_FAILS * 2):
            self.assertEqual(app.login({"initData": init}, "10.0.0.9")[0], 403)
        status, _, _ = app.login({"initData": init, "code": CODE}, "10.0.0.9")
        self.assertEqual(status, 200)


class CodeDisabledCase(unittest.TestCase):
    """03.12.2026: кода «по умолчанию» в исходниках нет. Пока FREE_CODE не
    задан, вход по коду закрыт — честным отказом, а не «принимается любой»."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="miniapp_nocode_")
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        conn.close()
        self.old_access_db, self.old_access_log = access.DB_PATH, os.environ.get("ACCESS_LOG")
        access.DB_PATH = os.path.join(self.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(self.tmp, "access_log.txt")
        # FREE_CODE в окружении теста может быть задан — убираем на время
        self.old_free_code = os.environ.pop("FREE_CODE", None)

    def tearDown(self):
        access.DB_PATH = self.old_access_db
        if self.old_access_log is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = self.old_access_log
        if self.old_free_code is not None:
            os.environ["FREE_CODE"] = self.old_free_code
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_login_is_refused_until_code_is_set(self):
        app = miniapp.App(self.db, free_code=None)
        self.assertIsNone(app.free_code)
        for code in ("anything", "PRYAMO-2026", ""):
            status, body, cookie = app.login({"code": code}, "10.0.0.5")
            self.assertEqual((status, cookie), (403, None), code)
            self.assertTrue(body["code_disabled"])
        # предел попыток не тратится: как только код задан, вход открывается
        app.free_code = CODE
        self.assertEqual(app.login({"code": CODE}, "10.0.0.5")[0], 200)


if __name__ == "__main__":
    unittest.main()
