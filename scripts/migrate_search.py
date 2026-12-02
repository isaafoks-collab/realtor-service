# -*- coding: utf-8 -*-
"""Идемпотентная миграция под поиск: price_history + колонки обогащения.

Запуск:
    python scripts/migrate_search.py --db listings.db
    python scripts/migrate_search.py --db listings.db --print-sql

Повторный запуск ничего не ломает: существующие колонки пропускаются,
таблица и индекс создаются через IF NOT EXISTS. Существующие данные
и колонки не меняются.
"""
import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import db_schema


def migration_sql():
    statements = []
    for decl in db_schema.LISTINGS_SEARCH:
        name = decl.split()[0]
        statements.append("ALTER TABLE listings ADD COLUMN %s;" % decl)
    statements.append(db_schema.PRICE_HISTORY_SQL + ";")
    statements.append(db_schema.PRICE_HISTORY_INDEX_SQL + ";")
    return statements


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.path.join(ROOT, "listings.db"))
    ap.add_argument("--print-sql", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1

    if args.print_sql:
        print("-- миграция поиска (%s)" % os.path.basename(args.db))
        for statement in migration_sql():
            print(statement)
        print()

    conn = sqlite3.connect(args.db)
    try:
        before = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
        db_schema.ensure(conn)
        after = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
        added = [name for name in sorted(after - before)]
        print("[OK] база: %s" % os.path.abspath(args.db))
        print("добавлено колонок: %s" % (", ".join(added) if added else "нет (уже были)"))
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        print("таблицы: %s" % ", ".join(tables))
        print("price_history: %d точек, %d лотов" % (
            conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0],
            conn.execute("SELECT COUNT(DISTINCT listing_id) FROM price_history").fetchone()[0]))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
