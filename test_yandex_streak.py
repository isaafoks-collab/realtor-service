# -*- coding: utf-8 -*-
"""Обход Яндекса обрывается после CAPTCHA_STREAK капч подряд, а раннер ставит
метку времени только городам, до которых обход дошёл (24.12.2026: обход всех
городов по две капчи длился до 15 минут и задерживал опрос горячего города).
Офлайн: сессии, ответы и паузы подменены."""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import parser_yandex  # noqa: E402

CITIES = ["Химки", "Подольск", "Мытищи", "Тверь", "Тула", "Рязань"]


class FakeResp:
    def __init__(self, captcha):
        self.captcha = bool(captcha)
        self.status_code = 200
        self.headers = {}
        self.text = "<html>SmartCaptcha</html>" if captcha else "{}"
        self.url = "https://realty.yandex.ru/x/kupit/kvartira/?sort=DATE_DESC"


class CaptchaStreakCase(unittest.TestCase):
    """Обход Яндекса: серия капч подряд останавливает его."""

    def setUp(self):
        self.outcomes, self.calls, self.lines = [], [], []
        self.enterContext(mock.patch.object(
            parser_yandex, "make_session",
            lambda *a, **k: type("S", (), {"headers": {},
                                           "get": lambda self, url, timeout=None: None})()))
        self.enterContext(mock.patch.object(parser_yandex, "pause", lambda *a, **k: None))
        self.enterContext(mock.patch.object(parser_yandex.time, "sleep", lambda s: None))
        self.enterContext(mock.patch.object(parser_yandex, "parse_root", lambda text: None))
        self.enterContext(mock.patch.object(
            parser_yandex, "page_is_foreign", lambda root, city, url="": ""))

        def fetch(getter, url, timeout=None):
            self.calls.append(url)
            return FakeResp(self.outcomes.pop(0) if self.outcomes else True)

        self.enterContext(mock.patch.object(parser_yandex, "fetch_with_backoff", fetch))
        self.enterContext(mock.patch.object(
            parser_yandex, "captcha_hit", lambda response: response.captcha))

    def walk(self, outcomes, cities=CITIES):
        self.outcomes = list(outcomes)
        data, stats, attempted = {"listings": {}, "owners": []}, {}, []
        with contextlib.redirect_stdout(io.StringIO()):
            total, owners, blocked = parser_yandex.collect_cities(
                cities, data, log=self.lines.append, stats=stats, attempted=attempted)
        return total, owners, blocked, stats, attempted

    def test_four_captchas_in_a_row_stop_the_walk(self):
        # страница с упорной капчей — это два запроса: первый и повтор
        total, owners, blocked, stats, attempted = self.walk([True] * 8)
        self.assertEqual((total, owners), (0, 0))
        self.assertEqual(stats["blocked"], parser_yandex.CAPTCHA_STREAK)
        self.assertEqual(attempted, CITIES[:2])          # по две страницы на город
        self.assertEqual(len(self.calls), 8)             # остальные города не тронуты
        self.assertIn("обход закончен", self.lines[-1])

    def test_successful_page_resets_the_streak(self):
        total, owners, blocked, stats, attempted = self.walk(
            [True, True, True, False, True, True, True, True, True, True, True, True])
        self.assertEqual(stats["pages"], 1)
        self.assertEqual(stats["blocked"], 5)
        self.assertEqual(attempted, CITIES[:3])
        self.assertEqual(len(self.calls), 12)

    def test_pages_that_pass_walk_everyone(self):
        total, owners, blocked, stats, attempted = self.walk([False] * 12)
        self.assertEqual(stats["pages"], 12)
        self.assertEqual(attempted, CITIES)
        self.assertNotIn("blocked", stats)

    def test_without_the_list_the_walk_still_works(self):
        self.outcomes = [True] * 8
        data, stats = {"listings": {}, "owners": []}, {}
        with contextlib.redirect_stdout(io.StringIO()):
            parser_yandex.collect_cities(CITIES, data, log=self.lines.append, stats=stats)
        self.assertEqual(stats["blocked"], parser_yandex.CAPTCHA_STREAK)

    def test_streak_is_four(self):
        # две капчи подряд — обычный флейп Яндекса, три — уже похоже на блок
        self.assertEqual(parser_yandex.CAPTCHA_STREAK, 4)


if __name__ == "__main__":
    unittest.main()
