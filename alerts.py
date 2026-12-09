# -*- coding: utf-8 -*-
"""Лента тревог сайта: что пошло не так — видно в интерфейсе, а не только
в журнале сервера (09.12.2026: «тихих поломок больше не должно быть»).

Хранилище — data/alerts.json (ALERTS_PATH), запись атомарная: читатель
(веб-приложение) всегда видит целый файл. Пишут утренний прогон, runner и
проверка сайта. Держим последние LIMIT записей.

Запись: {id, at (UTC, ISO), level: error|warn|info, source, text,
repeats, last_at}. Повтор той же тревоги в течение dedup_minutes не плодит
новые строки — у существующей растёт счётчик repeats. Текст проходит через
redact: токены в ленту не попадают.
"""
import datetime
import json
import os
import pathlib
import time

import jsonstore
from redact import redact

PATH = os.environ.get("ALERTS_PATH", os.path.join("data", "alerts.json"))
LIMIT = 200
LEVELS = ("error", "warn", "info")
DEDUP_MINUTES = 60


def _target(path):
    return PATH if path is None else path


def _stamp(now=None):
    moment = datetime.datetime.fromtimestamp(
        time.time() if now is None else now, datetime.timezone.utc)
    return moment.isoformat()


def _minutes_between(start_iso, end_iso):
    try:
        start = datetime.datetime.fromisoformat(start_iso)
        end = datetime.datetime.fromisoformat(end_iso)
        return (end - start).total_seconds() / 60.0
    except (TypeError, ValueError):
        return None


def load(path=None):
    """Записи от старых к новым. Файла нет или он битый — пусто."""
    try:
        data = json.loads(pathlib.Path(_target(path)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data
            if isinstance(item, dict) and isinstance(item.get("text"), str)]


def add(text, level="error", source="system", now=None, path=None,
        dedup_minutes=DEDUP_MINUTES):
    """Добавить тревогу и вернуть её запись. Уровень вне справочника
    считается ошибкой."""
    if level not in LEVELS:
        level = "error"
    records = load(path)
    stamp = _stamp(now)
    record = None
    if dedup_minutes:
        for item in reversed(records):
            if (item.get("source") == source and item.get("text") == text
                    and item.get("level") == level):
                age = _minutes_between(item.get("last_at") or item.get("at"), stamp)
                if age is not None and 0 <= age <= dedup_minutes:
                    item["repeats"] = int(item.get("repeats") or 0) + 1
                    item["last_at"] = stamp
                    record = item
                break
    if record is None:
        last_id = max([int(item.get("id") or 0) for item in records] or [0])
        record = {"id": last_id + 1, "at": stamp, "level": level,
                  "source": source, "text": redact(text), "repeats": 0}
        records.append(record)
    _save(records, path)
    return record


def _save(records, path):
    target = pathlib.Path(_target(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    jsonstore.dump_atomic(str(target), records[-LIMIT:], indent=1)


def latest(limit=50, level=None, path=None):
    """Последние записи от новыхых к старым."""
    records = load(path)
    if level in LEVELS:
        records = [item for item in records if item.get("level") == level]
    return list(reversed(records[-int(limit):]))


def summary(hours=24, now=None, path=None):
    """Для индикатора в шапке: сколько ошибок и предупреждений за последние
    hours часов и последняя ошибка."""
    stamp = _stamp(now)
    counts = {"error": 0, "warn": 0, "info": 0}
    last_error = None
    for item in reversed(load(path)):
        age = _minutes_between(item.get("last_at") or item.get("at"), stamp)
        if age is None or age < 0 or age > hours * 60:
            continue
        level = item.get("level")
        if level in counts:
            counts[level] += 1
        if level == "error" and last_error is None:
            last_error = item
    return {"error": counts["error"], "warn": counts["warn"],
            "info": counts["info"], "last_error": last_error}
