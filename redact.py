# -*- coding: utf-8 -*-
"""Секреты не уходят в журналы: текст ошибки проходит через redact().

03.12.2026: при сбое сети requests печатает адрес запроса целиком — вместе с
токеном бота, и токен попал в journalctl утреннего прогона. Git точно так же
печатает адрес удалённого репозитория (в нём GITHUB_REPO_TOKEN).
"""
import os
import re

# токен бота в адресе Telegram: /bot<id>:<секрет>/method
BOT_TOKEN_RE = re.compile(r"(bot\d+:)[A-Za-z0-9_-]{20,}")
# логин:пароль в адресе — https://user:password@host/
URL_CREDS_RE = re.compile(r"(://[^/\s:@]+:)[^@\s/]+(?=@)")
ENV_SECRETS = ("BOT_TOKEN", "BOT_TOKEN_OWNERS", "GITHUB_REPO_TOKEN", "FREE_CODE")
MIN_LEN = 6


def redact(text):
    """Строка без секретов: значения из окружения заменяются по имени, токены
    в адресах — по шаблону (журнал читает не тот процесс, что писал)."""
    out = str(text)
    for name in ENV_SECRETS:
        value = os.getenv(name, "").strip()
        if len(value) >= MIN_LEN:
            out = out.replace(value, "<скрыт:%s>" % name)
    out = URL_CREDS_RE.sub(r"\1<скрыт>", out)
    return BOT_TOKEN_RE.sub(r"\1<скрыт>", out)
