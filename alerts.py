# -*- coding: utf-8 -*-
"""Лента тревог сайта: что пошло не так — видно в интерфейсе, а не только
в журнале сервера (09.12.2026: «тихих поломок больше не должно быть»).

Хранилище — data/alerts.json (ALERTS_PATH), запись атомарная: читатель
(веб-приложение) всегда видит целый файл. Пишут утренний прогон, runner и
проверка сайта. Держим последние LIMIT записей. Диск: check_disk ставит
предупреждение с порога DISK_THRESHOLD_PCT (в процентах занятого, 23.12.2026).

Запись: {id, at (UTC, ISO), level: error|warn|info, source, text,
repeats, last_at}. Повтор той же тревоги в течение dedup_minutes не плодит
новые строки — у существующей растёт счётчик repeats. Текст проходит через
redact: токены в ленту не попадают.
"""
import datetime
import json
import math
import os
import pathlib
import shutil
import time

import jsonstore
from redact import redact

PATH = os.environ.get("ALERTS_PATH", os.path.join("data", "alerts.json"))
LIMIT = 200
LEVELS = ("error", "warn", "info")
DEDUP_MINUTES = 60
# Порог тревоги по диску, процентов занятого (решение мастера 17.12.2026: после
# чистки занято 83 %, журнал systemd без лимита дошёл до 773 МБ). Проверки
# диска в коде не было вовсе — теперь это делает runner (раз в час) и утренний
# прогон; то же число видно в /api/status и на /status.
DISK_THRESHOLD_PCT = 85
# Пока диск выше порога, повторы собираются в одну запись за сутки: иначе
# почасовая проверка занимала бы всю ленту.
DISK_DEDUP_MINUTES = 25 * 60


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


# --- Диск ---------------------------------------------------------------------

def disk_picture(path="/"):
    """Замер диска: занято в процентах — как показывает df (округление вверх,
    поэтому «85 %» здесь и в df одно и то же число) — и свободно в байтах.
    -> None, если замерить не удалось."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    whole = usage.used + usage.free
    if whole <= 0:
        return None
    return {"pct": int(math.ceil(usage.used * 100.0 / whole)),
            "free": usage.free}


def disk_text(picture, threshold=DISK_THRESHOLD_PCT):
    """Текст тревоги. При том же проценте не меняется — повторы сворачиваются."""
    free_mb = int(round(picture["free"] / 1048576.0 / 100.0) * 100)
    return ("диск занят на %d %% (свободно ≈%d МБ) — порог тревоги %d %%"
            % (picture["pct"], free_mb, threshold))


def check_disk(threshold=DISK_THRESHOLD_PCT, path="/", now=None, feed=None):
    """Диск занят не меньше threshold процентов — предупреждение в ленту
    (source="disk"). Ошибка замера не поднимается: -> (замер | None,
    запись | None)."""
    picture = disk_picture(path)
    if picture is None or picture["pct"] < threshold:
        return picture, None
    record = add(disk_text(picture, threshold), level="warn", source="disk",
                 now=now, path=feed, dedup_minutes=DISK_DEDUP_MINUTES)
    return picture, record
