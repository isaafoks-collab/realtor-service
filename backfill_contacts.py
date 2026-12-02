# -*- coding: utf-8 -*-
"""Дозаполнение контактов в listings.db по data/listings.json.

Правка ровно четырёх колонок: phone, phone_is_calltracking, address, photo_url.
price, title, first_seen, last_seen и остальное не трогаются.
Пустое в JSON не затирает уже известное значение: новое берётся, только если
старого нет. Номера берутся из открытых карточек ЦИАН, без обхода защиты.

Запуск:
    python backfill_contacts.py --dry-run      # что изменится, без записи
    python backfill_contacts.py                # боевой запуск

Перед боевым запуском обязателен бэкап:
    python db_backup.py listings.db data/listings_backup.sqlite
"""
import argparse
import json
import os
import sys

import db_schema
from contacts import contacts_of, listing_url

DB_PATH = "listings.db"
JSON_PATH = os.path.join("data", "listings.json")


def load_listings(path=JSON_PATH):
    data = json.load(open(path, encoding="utf-8"))
    return data.get("listings", data) or {}


def backfill(conn, listings, dry_run=False):
    """Возвращает статистику: (записано, без совпадения в базе, изменившихся)."""
    written = matched = changed = 0
    would = {"phone": 0, "ct": 0, "address": 0, "photo_url": 0}
    for lid, rec in listings.items():
        rec = rec or {}
        url = listing_url(lid, rec)
        row = conn.execute(
            "SELECT phone, phone_is_calltracking, address, photo_url "
            "FROM listings WHERE url=?", (url,)).fetchone()
        if row is None:
            continue
        matched += 1

        phone, ct, address, photo = contacts_of(rec)
        new_phone = phone or row[0] or None
        new_ct = row[1] if ct is None else ct
        if not new_phone:
            new_ct = None
        new_address = address or row[2] or None
        new_photo = photo or row[3] or None
        new = (new_phone, new_ct, new_address, new_photo)
        if new == tuple(row):
            continue
        changed += 1
        if phone and not row[0]:
            would["phone"] += 1
        if ct is not None and row[1] is None:
            would["ct"] += 1
        if address and not row[2]:
            would["address"] += 1
        if photo and not row[3]:
            would["photo_url"] += 1
        if not dry_run:
            conn.execute(
                "UPDATE listings SET phone=?, phone_is_calltracking=?, "
                "address=?, photo_url=? WHERE url=?",
                (new_phone, new_ct, new_address, new_photo, url))
            written += 1
    if not dry_run:
        conn.commit()
    return written, matched, changed, would


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="показать, что изменится, ничего не записывать")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--json", default=JSON_PATH)
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1
    if not os.path.exists(args.json):
        print("[ОШИБКА] json не найден: %s" % args.json)
        return 1

    import sqlite3
    listings = load_listings(args.json)
    conn = sqlite3.connect(args.db)
    try:
        db_schema.ensure(conn)      # колонки контактов появляются и на старой базе
        written, matched, changed, would = backfill(conn, listings, args.dry_run)
    finally:
        conn.close()

    mode = "DRY-RUN (ничего не записано)" if args.dry_run else "записано"
    print("[%s] json=%d, совпало с базой=%d, изменено=%d" %
          (mode, len(listings), matched, changed))
    print("новых: телефонов=%d, коллтрекинг=%d, адресов=%d, фото=%d" %
          (would["phone"], would["ct"], would["address"], would["photo_url"]))
    if not args.dry_run:
        print("обновлено строк: %d" % written)
    return 0


if __name__ == "__main__":
    sys.exit(main())
