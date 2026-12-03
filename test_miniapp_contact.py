# -*- coding: utf-8 -*-
"""Контакт собственника в Mini App (план B, G3): лот с заявкой на связи идёт
первым, номер отдаёт только /api/app/contact по сессии, каждое раскрытие —
в contact_view_log, итог звонка меняет статус заявки. Открытые / и
/api/search о контакте не знают.

Настоящий HTTP-сервер во временном каталоге, без сети и Telegram. Тесты
класса делят одну базу, поэтому ожидания считаются от её текущего состояния.
Запуск: python -m unittest test_miniapp_contact -v
"""
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import access
import db_schema
import miniapp
import warm_leads
import webapp

CODE = "TEST-CODE-2026"
TOKEN = "123456:TEST-NOT-A-REAL-TOKEN"
PHONE = "+79161234567"
LOT = "https://www.cian.ru/sale/flat/%s/"
# L1 — заявка на связи; L2 — «не знаем» с заявкой; L3 — без заявки (дешёвый);
# L4 — агент с заявкой; L5 — заявка выключена («агент» по звонку);
# L6 — заявка на связи; L7 — заявка на связи, тест «агент» его исключает.
L1, L2, L3, L4, L5, L6, L7 = (LOT % n for n in (111, 222, 333, 444, 555, 666, 777))
CONNECTED = [L1, L2, L6, L7]
PLAIN = [L3, L5]


class ContactCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="miniapp_contact_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        # база заявок — рядом с базой лотов, App находит её сам
        cls.leads = os.path.join(cls.tmp, "warm_leads.db")
        # журнал запросов заявок — тоже во временную папку
        cls.old_request_log = warm_leads.REQUEST_LOG_PATH
        warm_leads.REQUEST_LOG_PATH = os.path.join(cls.tmp, "leads_requests.txt")
        conn = sqlite3.connect(cls.db)
        db_schema.ensure(conn)
        rows = [
            (L1, "Одинцово", 6_500_000, 1),
            (L2, "Одинцово", 7_000_000, -1),
            (L3, "Одинцово", 5_000_000, 1),
            (L4, "Москва", 12_000_000, 2),
            (L5, "Одинцово", 8_000_000, 1),
            (L6, "Одинцово", 9_000_000, 1),
            (L7, "Одинцово", 9_500_000, 1),
        ]
        conn.executemany(
            "INSERT INTO listings (url, city, price, rooms, total_area, verdict, "
            "verdict_rules) VALUES (?,?,?,'2',54,?,'x')", rows)
        conn.commit()
        conn.close()
        cls.lead = {}
        for user, url, status in ((801, L1, "new"), (802, L2, "new"),
                                  (803, L4, "new"), (804, L5, "agent"),
                                  (805, L6, "new"), (806, L7, "new")):
            res, lead_id = warm_leads.save_lead(user, {
                "city": "Одинцово", "contact_phone": PHONE, "contact_via": "telegram",
                "consent_at": "2026-12-03T06:30:00+03:00"},
                db_path=cls.leads, request_log=os.path.join(cls.tmp, "req.txt"))
            assert res == "new", res
            warm_leads.link_lead(lead_id, user, url, "ref", db_path=cls.leads)
            if status != "new":
                warm_leads.set_status(lead_id, status, db_path=cls.leads)
            cls.lead[url] = lead_id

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
        warm_leads.REQUEST_LOG_PATH = cls.old_request_log
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # --- HTTP-помощники ------------------------------------------------------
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

    def get(self, path, cookie=None):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            headers={"Cookie": cookie} if cookie else {})
        return self._open(request)

    def post(self, path, payload, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        return self._open(request)

    def login(self):
        status, body, cookie = self.post("/api/app/session", {"code": CODE})
        self.assertEqual(status, 200, body)
        return cookie.split(";")[0]

    def lots(self, query, cookie):
        status, body, _ = self.get("/api/app/lots?limit=50&" + query, cookie)
        self.assertEqual(status, 200, body)
        return body

    def rows(self, sql, args=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def lead_status(self, url):
        conn = sqlite3.connect(self.leads)
        try:
            return conn.execute("SELECT status FROM leads WHERE id=?",
                                (self.lead[url],)).fetchone()[0]
        finally:
            conn.close()

    def verdict(self, url):
        return self.rows("SELECT verdict FROM listings WHERE url=?", (url,))[0][0]

    def connected_now(self):
        """Лоты с заявкой на связи, которые ещё не исключены как агентские."""
        return [url for url in CONNECTED if self.verdict(url) != 2]

    # --- подборка ------------------------------------------------------------
    def test_connected_lots_go_first_without_phone(self):
        body = self.lots("sort=price_asc", self.login())
        # сначала лоты с заявкой (между собой — по цене), затем остальные по цене
        self.assertEqual([item["url"] for item in body["items"]],
                         self.connected_now() + PLAIN)
        self.assertEqual(body["contact_total"], len(self.connected_now()))
        by_url = {item["url"]: item for item in body["items"]}
        self.assertEqual(by_url[L1]["contact"],
                         {"available": True, "lead_id": self.lead[L1]})
        self.assertEqual(by_url[L2]["contact"],
                         {"available": True, "lead_id": self.lead[L2]})
        self.assertEqual(by_url[L3]["contact"],
                         {"available": False, "lead_id": None})
        # номер собственника в подборке нет — ни в каком поле
        dumped = json.dumps(body)
        self.assertNotIn(PHONE, dumped)
        self.assertNotIn(PHONE.lstrip("+"), dumped)

    def test_contact_filter_and_lot_link(self):
        cookie = self.login()
        only = self.lots("contact=1&sort=price_desc", cookie)
        self.assertEqual([item["url"] for item in only["items"]],
                         list(reversed(self.connected_now())))
        self.assertEqual(only["total"], len(self.connected_now()))
        one = self.lots("lot=" + urllib.parse.quote(L3, safe=""), cookie)
        self.assertEqual([item["url"] for item in one["items"]], [L3])
        self.assertEqual(one["items"][0]["contact"]["available"], False)
        # агент и чужой лот по ссылке не открываются
        self.assertEqual(
            self.lots("lot=" + urllib.parse.quote(L4, safe=""), cookie)["items"], [])
        self.assertEqual(self.lots("lot=https://no/such/", cookie)["items"], [])

    def test_public_search_and_page_know_nothing(self):
        status, body, _ = self.get("/api/search?limit=50")
        self.assertEqual(status, 200)
        self.assertEqual([item["url"] for item in body["items"]],
                         [L3, L1, L5] + [url for url in (L6, L7) if self.verdict(url) == 1])
        text = json.dumps(body)
        for secret in (PHONE, "contact", "lead_id", "на связи"):
            self.assertNotIn(secret, text)
        status, page, _ = self.get("/")
        self.assertEqual(status, 200)
        self.assertNotIn(PHONE, page)
        self.assertNotIn("на связи", page)

    def test_app_page_has_contact_ui(self):
        status, page, _ = self.get("/app")
        self.assertEqual(status, 200)
        for needle in ("Собственник на связи", "Показать телефон собственника",
                       "'contact'", "get('lot')"):
            self.assertIn(needle, page)

    # --- раскрытие номера ----------------------------------------------------
    def test_contact_needs_session_and_connected_lead(self):
        self.assertEqual(self.post("/api/app/contact", {"url": L1})[0], 401)
        cookie = self.login()
        before = self.rows("SELECT COUNT(*) FROM contact_view_log")[0][0]
        for url in (L3, L4, L5, "https://no/such/"):
            self.assertEqual(self.post("/api/app/contact", {"url": url}, cookie)[0],
                             404, url)
        self.assertEqual(self.post("/api/app/contact", {}, cookie)[0], 400)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM contact_view_log")[0][0], before)

    def test_contact_returns_phone_and_logs_each_reveal(self):
        first, second = self.login(), self.login()
        for cookie in (first, second):
            status, body, _ = self.post("/api/app/contact", {"url": L1}, cookie)
            self.assertEqual(status, 200, body)
            self.assertEqual(body, {"ok": True, "phone": PHONE,
                                    "phone_label": "+7 916 123-45-67",
                                    "lead_id": self.lead[L1]})
        # «не знаем» с привязанной заявкой — контакт тоже отдаётся (решение мастера)
        status, body, _ = self.post("/api/app/contact", {"url": L2}, first)
        self.assertEqual((status, body["lead_id"]), (200, self.lead[L2]))
        log = self.rows(
            "SELECT listing_id, lead_id, user_id, viewed_at FROM contact_view_log "
            "WHERE listing_id IN (?, ?) ORDER BY id", (L1, L2))
        self.assertEqual([(row[0], row[1]) for row in log],
                         [(L1, self.lead[L1]), (L1, self.lead[L1]), (L2, self.lead[L2])])
        self.assertEqual(len({row[2] for row in log}), 2, "кто раскрыл — различимо")
        self.assertTrue(all(row[3] for row in log), "когда — записано")
        self.assertNotIn(PHONE, json.dumps([tuple(row) for row in log]),
                         "номер в журнал не пишем")

    # --- итог звонка ---------------------------------------------------------
    def test_call_result_changes_lead_status(self):
        cookie = self.login()

        def result(url, value):
            status, body, _ = self.post("/api/app/call_result",
                                        {"url": url, "result": value}, cookie)
            self.assertEqual(status, 200, body)
            return body

        self.assertEqual(result(L1, "no_answer").get("lead_status"), "no_answer")
        self.assertEqual(self.lead_status(L1), "no_answer")
        self.assertEqual(result(L1, "owner").get("lead_status"), "owner")
        self.assertEqual(self.lead_status(L1), "owner")
        self.assertNotIn("lead_status", result(L1, "no_answer"),
                         "подтверждённый собственник не сменяется на «не дозвонился»")
        self.assertEqual(self.lead_status(L1), "owner")
        # лот без заявки — статус нечего менять
        self.assertNotIn("lead_status", result(L3, "owner"))
        # «не знаем» с заявкой: звонок разрешён, лот остаётся «не знаем»
        self.assertEqual(self.post("/api/app/call", {"url": L2}, cookie)[0], 200)
        self.assertEqual(result(L2, "owner").get("lead_status"), "owner")
        self.assertEqual(self.lead_status(L2), "owner")
        self.assertEqual(self.verdict(L2), -1)
        # «агент»: лот исключается, контакт выключается
        self.assertEqual(result(L7, "agent").get("lead_status"), "agent")
        self.assertEqual(self.lead_status(L7), "agent")
        self.assertEqual(self.verdict(L7), 2)
        self.assertEqual(self.post("/api/app/contact", {"url": L7}, cookie)[0], 404)
        self.assertNotIn(L7, [item["url"] for item in self.lots("", cookie)["items"]])

    def test_start_call_only_for_shown_lots(self):
        cookie = self.login()
        self.assertEqual(self.post("/api/app/call", {"url": L2}, cookie)[0], 200)
        self.assertEqual(self.post("/api/app/call", {"url": L4}, cookie)[0], 404)
        # лот verdict=1 остаётся звонимым, даже когда его заявка выключена
        self.assertEqual(self.post("/api/app/call", {"url": L5}, cookie)[0], 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
