# -*- coding: utf-8 -*-
"""Обогащение базы по data/listings.json + первая точка в price_history.

Заполняет колонки: total_area, living_area, kitchen_area, floor_number,
floors_count, build_year, building_material, balconies_count, loggias_count,
ceiling_height, is_by_homeowner, is_calltracking_enabled, description_short,
condition_notes, newbuilding_status, deal_flags.

Первая точка цены — цена + дата публикации (raw.addedTimestamp), не «сейчас».
Повторный запуск безопасен: пустое значение не затирает уже известное,
точка с той же датой не дублируется.

Запуск:
    python scripts/backfill_enrich.py                  # dry-run
    python scripts/backfill_enrich.py --apply          # запись
    python scripts/backfill_enrich.py --apply --limit 3
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import db_schema
from contacts import listing_url
from enrich import ENRICH_COLUMNS, enrich

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_JSON = os.path.join(ROOT, "data", "listings.json")

SELECT_SQL = (
    "SELECT " + ", ".join(ENRICH_COLUMNS) + " FROM listings WHERE url=?"
)
UPDATE_SQL = (
    "UPDATE listings SET "
    + ", ".join("%s = COALESCE(?, %s)" % (col, col) for col in ENRICH_COLUMNS)
    + " WHERE url=?"
)
PRICE_SQL = (
    "INSERT OR IGNORE INTO price_history (listing_id, price, captured_at) "
    "VALUES (?,?,?)"
)
PRICE_EXISTS_SQL = (
    "SELECT 1 FROM price_history WHERE listing_id=? AND captured_at=?"
)


def load_listings(path):
    data = json.load(open(path, encoding="utf-8"))
    return data.get("listings", data) or {}


def run(conn, listings, apply=False, limit=0):
    stats = {
        "json": len(listings),
        "matched": 0,
        "missing": 0,
        "enriched": 0,
        "price_points": 0,
        "price_exists": 0,
        "empty": {col: 0 for col in ENRICH_COLUMNS},
    }
    processed = 0
    for lid, rec in listings.items():
        if limit and processed >= limit:
            break
        rec = rec or {}
        url = listing_url(lid, rec)
        row = conn.execute(SELECT_SQL, (url,)).fetchone()
        if row is None:
            stats["missing"] += 1
            continue
        stats["matched"] += 1
        processed += 1

        values = enrich(lid, rec)
        has_new = any(values.get(col) is not None for col in ENRICH_COLUMNS)
        if has_new:
            stats["enriched"] += 1

        for index, col in enumerate(ENRICH_COLUMNS):
            if values.get(col) is None and row[index] is None:
                stats["empty"][col] += 1

        if apply and has_new:
            params = [values.get(col) for col in ENRICH_COLUMNS] + [url]
            conn.execute(UPDATE_SQL, params)

        price = values.get("price")
        captured_at = values.get("captured_at")
        if price is not None and captured_at:
            if apply:
                before = conn.total_changes
                conn.execute(PRICE_SQL, (url, price, captured_at))
                if conn.total_changes > before:
                    stats["price_points"] += 1
                else:
                    stats["price_exists"] += 1
            else:
                if conn.execute(PRICE_EXISTS_SQL, (url, captured_at)).fetchone():
                    stats["price_exists"] += 1
                else:
                    stats["price_points"] += 1

    if apply:
        conn.commit()
    return stats


def print_stats(stats, apply, limit):
    mode = "ЗАПИСЬ" if apply else "DRY-RUN (ничего не записано)"
    print("[%s] json=%d, совпало с базой=%d, без пары=%d%s" % (
        mode, stats["json"], stats["matched"], stats["missing"],
        (", лимит=%d" % limit) if limit else ""))
    print("обогащено лотов=%d, точек цены %s=%d (уже было=%d)" % (
        stats["enriched"], "записано" if apply else "к записи",
        stats["price_points"], stats["price_exists"]))
    print("пусто после заполнения:")
    for col in ENRICH_COLUMNS:
        print("  %-24s %d" % (col, stats["empty"][col]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--apply", action="store_true",
                    help="записать в базу (без флага — только показать)")
    ap.add_argument("--limit", type=int, default=0,
                    help="обработать только первые N совпавших лотов")
    args = ap.parse_args(argv)

    for path in (args.db, args.json):
        if not os.path.exists(path):
            print("[ОШИБКА] не найдено: %s" % path)
            return 1

    listings = load_listings(args.json)
    conn = sqlite3.connect(args.db)
    try:
        db_schema.ensure(conn)          # миграция идемпотентна
        stats = run(conn, listings, apply=args.apply, limit=args.limit)
    finally:
        conn.close()
    print_stats(stats, args.apply, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
