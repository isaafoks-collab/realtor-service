# -*- coding: utf-8 -*-
"""Клиент нашего же тестового сервера (для тестов веб-приложения).

Сервер поднимается в тесте на 127.0.0.1 с временным портом. Хост здесь всегда
127.0.0.1, порт — целое число, путь начинается с «/»: внешние адреса этот
клиент запросить не может.
"""
import http.client
import json


class Reply:
    def __init__(self, status, body, headers):
        self.status = status
        self.body = body
        self.headers = headers

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def text(self):
        return self.body.decode("utf-8")


def request(port, path, method="GET", body=None, headers=None, timeout=10):
    """-> Reply. body — словарь: уходит JSON-ом (Content-Type ставится сам)."""
    port = int(port)
    if not 0 < port < 65536:
        raise ValueError("порт тестового сервера: %r" % (port,))
    if not path.startswith("/"):
        raise ValueError("путь должен начинаться с «/»: %r" % (path,))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        payload = None
        sent_headers = dict(headers or {})
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            sent_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=sent_headers)
        response = conn.getresponse()
        data = response.read()
        return Reply(response.status, data, response.headers)
    finally:
        conn.close()
