# -*- coding: utf-8 -*-
"""Секреты не уходят в журналы (redact.py).

03.12.2026: сбой сводки напечатал в journalctl адрес Telegram с токеном бота.
Строки-«токены» собираются на лету: в файлах репозитория их быть не должно
(предполётная проверка такие строки ищет).
Запуск: python -m unittest test_redact"""
import contextlib
import io
import os
import unittest
from unittest import mock

import daily_digest
import redact
import runner


def fake_token():
    """Строка вида <id>:<35 символов> — формат настоящего токена, значение выдумано."""
    tail = "".join(chr(ord("A") + i % 26) for i in range(35))
    return "123456789:" + tail


class TestRedact(unittest.TestCase):
    def test_bot_token_in_telegram_url(self):
        token = fake_token()
        text = ("HTTPSConnectionPool(host='api.telegram.org', port=443): Max "
                "retries exceeded with url: /bot%s/sendMessage" % token)
        out = redact.redact(text)
        self.assertNotIn(token, out)
        self.assertIn("/bot123456789:<скрыт>/sendMessage", out)
        # остальная часть ошибки сохраняется — её читает человек
        self.assertIn("Max retries exceeded", out)
        self.assertIn("api.telegram.org", out)

    def test_password_in_repo_url(self):
        out = redact.redact(
            "fatal: unable to access 'https://x-access-token:gho_example_value"
            "@github.com/isaafoks-collab/realtor-service.git/': "
            "Could not resolve host")
        self.assertNotIn("gho_example_value", out)
        self.assertIn("https://x-access-token:<скрыт>@github.com", out)

    def test_url_with_port_and_without_password_untouched(self):
        text = "Поиск: http://127.0.0.1:8000/  https://techspendaudit.com/app"
        self.assertEqual(redact.redact(text), text)

    def test_env_secret_masked_by_name(self):
        # значение из окружения маскируется даже там, где шаблон не узнает токен
        with mock.patch.dict(os.environ, {"GITHUB_REPO_TOKEN": "abc123xyz789"}):
            out = redact.redact("remote: токен abc123xyz789 отклонён")
        self.assertNotIn("abc123xyz789", out)
        self.assertIn("<скрыт:GITHUB_REPO_TOKEN>", out)

    def test_short_env_value_not_masked(self):
        # короткое значение (например «1») не превращает журнал в решето
        with mock.patch.dict(os.environ, {"FREE_CODE": "1"}):
            self.assertEqual(redact.redact("лотов: 123, ошибок: 1"),
                             "лотов: 123, ошибок: 1")

    def test_plain_russian_text_unchanged(self):
        text = "[03.12 14:39:02] [ДЕНЬ] на ход: Одинцово, Химки — цен: 5 000 000 ₽"
        self.assertEqual(redact.redact(text), text)

    def test_non_string_input(self):
        self.assertEqual(redact.redact(RuntimeError("x")), "x")


class TestLogsUseRedact(unittest.TestCase):
    """Журналы runner и сводки проходят через redact: тот, кто пишет строку,
    не обязан помнить про токены."""

    def test_digest_log_masks_token(self):
        token = fake_token()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            daily_digest.log("[СВОДКА] сбой отправки: ConnectionError: "
                             "/bot%s/sendMessage" % token)
        self.assertNotIn(token, buf.getvalue())
        self.assertIn("<скрыт>", buf.getvalue())

    def test_runner_log_masks_token(self):
        token = fake_token()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            runner.log("[GIT] сбой: https://x-access-token:%s@github.com/x.git"
                       % token)
        self.assertNotIn(token, buf.getvalue())
        self.assertIn("[GIT] сбой:", buf.getvalue())
