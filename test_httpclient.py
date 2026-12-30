# -*- coding: utf-8 -*-
"""Приёмы Miraines в httpclient: pause() и fetch_with_backoff().
Запуск: python -m unittest test_httpclient"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import httpclient


def fake_send(seq):
    """seq: список (response|Exception) — выдаётся по одному за вызов."""
    state = {"i": 0}

    def sender(url, **kw):
        item = seq[state["i"]]
        state["i"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    sender.count = lambda: state["i"]
    return sender


class Resp:
    def __init__(self, code=200):
        self.status_code = code


class TestPause(unittest.TestCase):
    def test_pause_within_jitter_bounds(self):
        sleeps = []
        httpclient.pause(10, jitter=0.3, sleep=sleeps.append)
        for _ in range(50):
            httpclient.pause(10, jitter=0.3, sleep=sleeps.append)
        self.assertTrue(all(7.0 <= s <= 13.0 for s in sleeps), sleeps[:5])


class TestFetchWithBackoff(unittest.TestCase):
    def test_retries_429_then_200(self):
        sleeps = []
        send = fake_send([Resp(429), Resp(429), Resp(200)])
        r = httpclient.fetch_with_backoff(send, "http://x",
                                          sleep=sleeps.append, fallback_sleep=2.0)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_ok_immediate(self):
        sleeps = []
        send = fake_send([Resp(200)])
        httpclient.fetch_with_backoff(send, "http://x", sleep=sleeps.append)
        self.assertEqual(sleeps, [])

    def test_retries_on_439_and_403(self):
        for code in (439, 403):
            sleeps = []
            send = fake_send([Resp(code), Resp(200)])
            r = httpclient.fetch_with_backoff(send, "http://x", sleep=sleeps.append)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(sleeps, [2.0])

    def test_network_error_retried_then_success(self):
        sleeps = []
        send = fake_send([ConnectionError("битый сокет"), Resp(200)])
        r = httpclient.fetch_with_backoff(send, "http://x", sleep=sleeps.append)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(send.count(), 2)

    def test_exhausted_all_429_returns_last(self):
        send = fake_send([Resp(429), Resp(429), Resp(429)])
        r = httpclient.fetch_with_backoff(send, "http://x",
                                          sleep=lambda d: None, attempts=3)
        self.assertEqual(r.status_code, 429)

    def test_network_error_last_attempt_raises(self):
        send = fake_send([ConnectionError("x"), ConnectionError("y")])
        with self.assertRaises(ConnectionError):
            httpclient.fetch_with_backoff(send, "http://x",
                                          sleep=lambda d: None, attempts=2)


class TestEgress(unittest.TestCase):
    """Исходящий адрес парсеров — второй IP сервера (30.12.2026: основной адрес
    забанен в Яндексе; переменная REALTOR_EGRESS_IP)."""

    INTERFACE = httpclient.CurlOpt.INTERFACE

    def test_without_the_variable_the_main_address_is_used(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(httpclient.EGRESS_ENV, None)
            self.assertNotIn(self.INTERFACE, httpclient.session_options())

    def test_local_address_from_the_variable_is_bound(self):
        with mock.patch.dict(os.environ, {httpclient.EGRESS_ENV: " 127.0.0.1 "}):
            self.assertEqual(httpclient.session_options()[self.INTERFACE], b"127.0.0.1")

    def test_address_not_on_this_machine_is_ignored(self):
        # адрес ещё не поднят на интерфейсе (деплой пришёл раньше настройки сети)
        with mock.patch.dict(os.environ, {httpclient.EGRESS_ENV: "203.0.113.7"}):
            self.assertNotIn(self.INTERFACE, httpclient.session_options())

    def test_garbage_is_ignored(self):
        for value in ("", "  ", "eth0", "185.237.186.68; id", "example.com"):
            with mock.patch.dict(os.environ, {httpclient.EGRESS_ENV: value}):
                self.assertNotIn(self.INTERFACE, httpclient.session_options(), value)

    @unittest.skipIf(sys.platform == "win32",
                     "в Windows нельзя привязаться к 127.0.0.2 — проверка для Linux")
    def test_requests_really_leave_from_that_address(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        seen = {}

        class Echo(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["peer"] = self.client_address[0]
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.dict(os.environ, {httpclient.EGRESS_ENV: "127.0.0.2"}):
                sess = httpclient.session()
                sess.get("http://127.0.0.1:%d/" % server.server_address[1], timeout=10)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(seen.get("peer"), "127.0.0.2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
