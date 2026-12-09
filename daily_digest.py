# -*- coding: utf-8 -*-
"""Утренняя сводка: новые лоты-собственники за 24 часа — на сайт.

С 09.12.2026 сводка не уходит в Telegram (приказ мастера: Telegram не
используется нигде — ни пинги, ни алерты, ни дайджесты). Утренний прогон
записывает сводку в data/digest.json, страница /digest показывает её риэлтору
после входа по коду доступа.

Правила:
- выборка: verdict=1 (подтверждённый собственник), sent_at IS NULL,
  price IS NOT NULL, detected_at >= (UTC сейчас - 24ч);
- пустая выборка → exit 0, прежняя сводка на месте (без шума);
- сводка чанками <=3500 символов (текст удобно переслать одним сообщением);
- после записи файла: sent_at=now_utc для лотов сводки (partial success
  больше не нужен: файл либо записан целиком, либо нет) + снятие их записей
  из notify_queue;
- не удалось записать → тревога в ленту сайта (alerts.py), exit 1.
Запуск: python daily_digest.py [--limit N]
"""
import datetime
import json
import os
import pathlib
import sqlite3
import sys

import alerts
import db_schema
import jsonstore
from owner_classifier import OWNER_SQL
from redact import redact

DB_PATH = os.environ.get("LISTINGS_DB", "listings.db")
DIGEST_PATH = os.environ.get("DIGEST_PATH", os.path.join("data", "digest.json"))
MAX_ITEMS = 40
WINDOW_HOURS = 24
CHUNK_LIMIT = 3500
SOURCE = "digest"


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def log(msg):
    # журнал читает человек: текст ошибки идёт с маской на токены (redact)
    print(redact(msg), flush=True)


def select_new(conn, since_iso, limit=MAX_ITEMS):
    """(rows, total) — строки и полный счёт выборки (для лога переполнения).
    Строка: url, city, title, price, rooms, area, detected_at, published_at."""
    where = ("WHERE %s AND sent_at IS NULL AND price IS NOT NULL "
             "AND detected_at >= ?" % OWNER_SQL)
    total = conn.execute("SELECT COUNT(*) FROM listings %s" % where,
                         (since_iso,)).fetchone()[0]
    rows = conn.execute(
        "SELECT url, city, title, price, rooms, area, detected_at, "
        "published_at FROM listings %s "
        "ORDER BY detected_at DESC LIMIT ?" % where,
        (since_iso, limit)).fetchall()
    return rows, total


def fmt_price(price):
    return "{:,.0f}".format(price).replace(",", " ") + " ₽"


def fmt_row(row):
    url, city, title, price, rooms, area = row[:6]
    parts = []
    if city:
        parts.append("[%s]" % city)
    if rooms:
        parts.append(str(rooms))
    if area:
        parts.append("%g м²" % area)
    if price:
        parts.append(fmt_price(price))
    return "— %s — %s" % (" ".join(parts) if parts else "лот", url)


def build_text(rows):
    """→ (chunks, chunks_urls): тексты чанков <=CHUNK_LIMIT и список url
    на каждый чанк."""
    ordered = sorted(rows, key=lambda r: (r[1] or "",))
    lines = [(r[0], fmt_row(r)) for r in ordered]
    chunks, chunks_urls = [], []
    cur_lines, cur_urls, cur_len = [], [], 0
    for url, line in lines:
        extra = len(line) + 1
        if cur_lines and cur_len + extra > CHUNK_LIMIT - 80:
            chunks.append(cur_lines)
            chunks_urls.append(cur_urls)
            cur_lines, cur_urls, cur_len = [], [], 0
        cur_lines.append(line)
        cur_urls.append(url)
        cur_len += extra
    if cur_lines:
        chunks.append(cur_lines)
        chunks_urls.append(cur_urls)
    texts = []
    for i, (chunk_lines, chunk_urls) in enumerate(zip(chunks, chunks_urls)):
        header = "Свежие собственники за 24ч (часть %d/%d): %d шт." % (
            i + 1, len(chunks), len(chunk_urls))
        texts.append(header + "\n" + "\n".join(chunk_lines))
    return texts, chunks_urls


def build_digest(rows, total, now_iso):
    """Сводка для сайта: лоты карточками и те же лоты одним текстом."""
    texts, _ = build_text(rows)
    items = []
    for row in rows:
        items.append({
            "url": row[0], "city": row[1], "title": row[2], "price": row[3],
            "rooms": row[4], "area": row[5],
            "detected_at": row[6] if len(row) > 6 else None,
            "published_at": row[7] if len(row) > 7 else None,
        })
    return {"at": now_iso, "count": len(items), "total": total,
            "over_limit": max(0, total - len(items)),
            "items": items, "texts": texts}


def _target(path):
    return DIGEST_PATH if path is None else path


def write_digest(digest, path=None):
    """Записать сводку атомарно (на месте всегда целый файл)."""
    target = pathlib.Path(_target(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    jsonstore.dump_atomic(str(target), digest, indent=1)
    return str(target)


def load_digest(path=None):
    """Последняя сводка или None (файла нет, битый или пустой)."""
    try:
        data = json.loads(pathlib.Path(_target(path)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    return data


def mark_sent(conn, sent_urls, now_iso):
    for url in sent_urls:
        conn.execute("UPDATE listings SET sent_at=? WHERE url=?",
                     (now_iso, url))
    conn.commit()


def clear_queue(conn, sent_urls, now_iso):
    """Снять из notify_queue записи, чей url вошёл в сводку."""
    wanted = set(sent_urls)
    ids = [r[0] for r in db_schema.pending(conn) if r[1] in wanted]
    if ids:
        db_schema.mark_delivered(conn, ids, now_iso)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    limit = MAX_ITEMS
    if "--limit" in argv:
        i = argv.index("--limit")
        limit = int(argv[i + 1])

    conn = sqlite3.connect(DB_PATH)
    try:
        db_schema.ensure(conn)
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(hours=WINDOW_HOURS)).isoformat()
        rows, total = select_new(conn, since, limit=limit)
        if total == 0:
            log("[СВОДКА] новых собственников за 24ч: 0 — сводка на сайте не меняется")
            return 0
        if total > len(rows):
            log("[СВОДКА] не влезло: %d лотов сверх лимита %d" %
                (total - len(rows), limit))
        now_iso = utc_now_iso()
        digest = build_digest(rows, total, now_iso)
        try:
            write_digest(digest)
        except Exception as error:  # noqa: BLE001 - ошибка записи: тревога, не тишина
            # текст ошибки уходит в журнал и в ленту тревог — без токенов
            reason = redact("%s: %s" % (type(error).__name__, error))
            log("[СВОДКА] не записалась: %s" % reason)
            try:
                alerts.add("[СБОЙ] сводка собственников не записалась: %s" % reason,
                           source=SOURCE)
            except Exception:  # noqa: BLE001 - лента недоступна: скажет журнал
                log("[СВОДКА] лента тревог недоступна")
            return 1
        sent_urls = [row[0] for row in rows]
        mark_sent(conn, sent_urls, now_iso)
        clear_queue(conn, sent_urls, now_iso)
        log("[СВОДКА] записана на сайт (/digest): %d лотов, %d сообщений" %
            (len(sent_urls), len(digest["texts"])))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
