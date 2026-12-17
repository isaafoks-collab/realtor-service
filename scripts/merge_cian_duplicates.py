# -*- coding: utf-8 -*-
"""Схлопывание дублей ЦИАН в базе: одно объявление — одна строка.

Причина (10.12.2026): адаптеры Фазы 2 (sources/) записывали лот по адресу
из fullUrl оффера — поддомен города и параметр поиска
(https://odintsovo.cian.ru/sale/flat/123/?context=4.…), а конвейер — по
https://www.cian.ru/sale/flat/123/. Одно объявление лежало двумя строками,
а поиск лота по id («Первый звонок», связка заявки) падал с «id подходит
нескольким лотам». С 10.12 оба входа приводят адрес к одному виду
(contacts.canonical_url); здесь убирается накопленное.

Для каждого объявления остаётся строка с каноническим адресом (нет такой —
самая ранняя, и она переименовывается в каноническую). Пустые поля в ней
заполняются из дублей (сначала из самых свежих), известные значения не
затираются; первое появление — самое раннее, последний сбор — самый
поздний; признаки (собственник, падение цены, риск агента) не теряются.
История цены, очередь уведомлений и журналы переезжают на оставшийся
адрес; метка человека (агент по звонку) не теряется. Буфер
data/listings.json не трогается: записи в нём лежат по id, конвейер и так
пишет канонический адрес. Запускать, когда конвейер не пишет в базу.

    python scripts/merge_cian_duplicates.py            # dry-run: что будет сделано
    python scripts/merge_cian_duplicates.py --apply    # запись, с копией базы
"""
import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import owner_classifier
import db_schema
from contacts import canonical_url
from enrich import ENRICH_COLUMNS
from scripts.clean_pollution import has_table, make_backups

DEFAULT_DB = os.path.join(ROOT, "listings.db")
# Что делает значение из дубля с оставшейся строкой:
# FILL — пустое заполняется (сначала самым свежим дублем), известное не трогается
FILL = ("city", "region", "title", "price", "rooms", "area", "author_type",
        "floor", "floors_total", "published_at", "sent_at", "phone",
        "address", "photo_url") + tuple(ENRICH_COLUMNS) + (
        "cadastral_number", "address_norm", "phone_source")
# EARLIEST — самое раннее из известных, LATEST — самое позднее
EARLIEST = ("first_seen", "detected_at")
LATEST = ("last_seen",)
# FLAGS — максимум: признак остаётся, если был хоть у одной строки
FLAGS = ("is_owner", "price_dropped", "agent_risk")
MERGE_COLUMNS = tuple(dict.fromkeys(
    FILL + EARLIEST + LATEST + FLAGS
    + ("phone_is_calltracking", "verdict", "verdict_rules")))
# Колонки MERGE_COLUMNS в порядке UPDATE_SQL (литерал; тест сверяет порядок)
UPDATE_ORDER = (
    "city", "region", "title", "price", "rooms", "area", "author_type",
    "floor", "floors_total", "published_at", "sent_at", "phone", "address",
    "photo_url", "total_area", "living_area", "kitchen_area", "floor_number",
    "floors_count", "build_year", "building_material", "balconies_count",
    "loggias_count", "ceiling_height", "is_by_homeowner",
    "is_calltracking_enabled", "description_short", "condition_notes",
    "newbuilding_status", "deal_flags", "activated_at", "cadastral_number",
    "address_norm", "phone_source", "first_seen", "detected_at", "last_seen",
    "is_owner", "price_dropped", "agent_risk", "phone_is_calltracking",
    "verdict", "verdict_rules")
UPDATE_SQL = (
    "UPDATE listings SET city=?, region=?, title=?, price=?, rooms=?, area=?, "
    "author_type=?, floor=?, floors_total=?, published_at=?, sent_at=?, "
    "phone=?, address=?, photo_url=?, total_area=?, living_area=?, "
    "kitchen_area=?, floor_number=?, floors_count=?, build_year=?, "
    "building_material=?, balconies_count=?, loggias_count=?, "
    "ceiling_height=?, is_by_homeowner=?, is_calltracking_enabled=?, "
    "description_short=?, condition_notes=?, newbuilding_status=?, "
    "deal_flags=?, activated_at=?, cadastral_number=?, address_norm=?, "
    "phone_source=?, first_seen=?, detected_at=?, last_seen=?, is_owner=?, "
    "price_dropped=?, agent_risk=?, phone_is_calltracking=?, verdict=?, "
    "verdict_rules=? WHERE url=?")
# связанные таблицы, где ключ лота — его адрес в базе
LINKED = ("price_history", "notify_queue", "call_log", "contact_view_log",
          "listing_sources", "raw_listings")


def blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def offer_id(url):
    """id объявления по адресу, '' — в адресе числа нет."""
    return str(canonical_url(url)).rstrip("/").rsplit("/", 1)[-1]


def groups_of(rows):
    """Группы дублей: канонический адрес -> [оставшаяся строка, дубли…].
    Оставшаяся — строка с каноническим адресом, нет такой — самая ранняя."""
    by_key = defaultdict(list)
    for row in rows:
        by_key[canonical_url(row["url"])].append(row)
    groups = {}
    for key, group in by_key.items():
        if len(group) > 1:
            groups[key] = sorted(group, key=lambda row: (
                row["url"] != key, row["detected_at"] or "", row["url"]))
    return groups


def merge_row(head, extras, columns):
    """Значения оставшейся строки после слияния (только MERGE_COLUMNS)."""
    rows = [head] + extras
    merged = {}
    fresh_first = sorted(extras, key=lambda row: row["last_seen"] or "",
                         reverse=True)
    for name in FILL:
        if name not in columns:
            continue
        merged[name] = head.get(name)
        if blank(merged[name]):
            for extra in fresh_first:
                if not blank(extra.get(name)):
                    merged[name] = extra[name]
                    break
    for name in EARLIEST + LATEST:
        if name not in columns:
            continue
        stamps = [row[name] for row in rows if not blank(row.get(name))]
        merged[name] = (min(stamps) if name in EARLIEST else max(stamps)) \
            if stamps else head.get(name)
    for name in FLAGS:
        if name not in columns:
            continue
        values = [row[name] for row in rows if isinstance(row.get(name), int)]
        merged[name] = max(values) if values else head.get(name)
    # признак коллтрекинга осмыслен, только когда номер известен
    merged["phone_is_calltracking"] = head.get("phone_is_calltracking")
    if blank(merged["phone_is_calltracking"]) and not blank(merged.get("phone")):
        for extra in fresh_first:
            if not blank(extra.get("phone_is_calltracking")):
                merged["phone_is_calltracking"] = extra["phone_is_calltracking"]
                break
    return merged


def merged_verdict(head, extras, rules):
    """(verdict, verdict_rules): метка человека финальна — берётся из той
    строки, где она есть; иначе вердикт оставшейся строки, а если он не
    считался — самый свежий из дублей."""
    marked = [row for row in [head] + extras
              if not blank(row.get("verdict"))
              and owner_classifier.human_marked(row.get("verdict_rules"), rules)]
    if marked:
        return marked[0]["verdict"], marked[0]["verdict_rules"]
    if not blank(head.get("verdict")):
        return head["verdict"], head.get("verdict_rules")
    for extra in sorted(extras, key=lambda row: row["last_seen"] or "",
                        reverse=True):
        if not blank(extra.get("verdict")):
            return extra["verdict"], extra.get("verdict_rules")
    return head.get("verdict"), head.get("verdict_rules")


def count_linked(conn, url):
    """{таблица: строк, связанных с адресом} — только для существующих таблиц."""
    counts = Counter()
    if has_table(conn, "price_history"):
        counts["price_history"] = conn.execute(
            "SELECT COUNT(*) FROM price_history WHERE listing_id=?", (url,)).fetchone()[0]
    if has_table(conn, "notify_queue"):
        counts["notify_queue"] = conn.execute(
            "SELECT COUNT(*) FROM notify_queue WHERE url=?", (url,)).fetchone()[0]
    if has_table(conn, "call_log"):
        counts["call_log"] = conn.execute(
            "SELECT COUNT(*) FROM call_log WHERE listing_id=?", (url,)).fetchone()[0]
    if has_table(conn, "contact_view_log"):
        counts["contact_view_log"] = conn.execute(
            "SELECT COUNT(*) FROM contact_view_log WHERE listing_id=?", (url,)).fetchone()[0]
    if has_table(conn, "listing_sources"):
        counts["listing_sources"] = conn.execute(
            "SELECT COUNT(*) FROM listing_sources WHERE listing_id=?", (url,)).fetchone()[0]
    if has_table(conn, "raw_listings"):
        counts["raw_listings"] = conn.execute(
            "SELECT COUNT(*) FROM raw_listings WHERE url=?", (url,)).fetchone()[0]
    return counts


def move_linked(conn, keep, gone, done):
    """Строки таблиц, связанные с адресом gone, — на адрес keep. Конфликт
    уникальности (та же точка цены, тот же ждущий адрес в очереди) оставляет
    строку у gone — она удаляется вместе с ним и считается в отчёте."""
    if has_table(conn, "price_history"):
        done["price_history"] += conn.execute(
            "UPDATE OR IGNORE price_history SET listing_id=? WHERE listing_id=?",
            (keep, gone)).rowcount
        done["conflict_price_history"] += conn.execute(
            "DELETE FROM price_history WHERE listing_id=?", (gone,)).rowcount
    if has_table(conn, "notify_queue"):
        done["notify_queue"] += conn.execute(
            "UPDATE OR IGNORE notify_queue SET url=? WHERE url=?",
            (keep, gone)).rowcount
        done["conflict_notify_queue"] += conn.execute(
            "DELETE FROM notify_queue WHERE url=?", (gone,)).rowcount
    if has_table(conn, "call_log"):
        done["call_log"] += conn.execute(
            "UPDATE OR IGNORE call_log SET listing_id=? WHERE listing_id=?",
            (keep, gone)).rowcount
        done["conflict_call_log"] += conn.execute(
            "DELETE FROM call_log WHERE listing_id=?", (gone,)).rowcount
    if has_table(conn, "contact_view_log"):
        done["contact_view_log"] += conn.execute(
            "UPDATE OR IGNORE contact_view_log SET listing_id=? WHERE listing_id=?",
            (keep, gone)).rowcount
        done["conflict_contact_view_log"] += conn.execute(
            "DELETE FROM contact_view_log WHERE listing_id=?", (gone,)).rowcount
    if has_table(conn, "listing_sources"):
        done["listing_sources"] += conn.execute(
            "UPDATE OR IGNORE listing_sources SET listing_id=? WHERE listing_id=?",
            (keep, gone)).rowcount
        done["conflict_listing_sources"] += conn.execute(
            "DELETE FROM listing_sources WHERE listing_id=?", (gone,)).rowcount
    if has_table(conn, "raw_listings"):
        done["raw_listings"] += conn.execute(
            "UPDATE OR IGNORE raw_listings SET url=? WHERE url=?",
            (keep, gone)).rowcount
        done["conflict_raw_listings"] += conn.execute(
            "DELETE FROM raw_listings WHERE url=?", (gone,)).rowcount


def apply(conn, groups, columns, rules):
    """Одной транзакцией: сливает каждую группу, переносит связанные строки,
    удаляет дубли. Возвращает счётчики."""
    done = Counter()
    for key, group in groups.items():
        head, extras = group[0], group[1:]
        merged = merge_row(head, extras, columns)
        merged["verdict"], merged["verdict_rules"] = merged_verdict(
            head, extras, rules)
        conn.execute(UPDATE_SQL, tuple(
            merged.get(name) for name in UPDATE_ORDER) + (head["url"],))
        gone = [row["url"] for row in extras]
        extra_urls = set(gone)
        if head["url"] != key:
            conn.execute("UPDATE listings SET url=? WHERE url=?",
                         (key, head["url"]))
            gone.insert(0, head["url"])
            done["renamed"] += 1
        for url in gone:
            if url in extra_urls:
                # журнал слияний: что переезжает с удаляемого дубля
                before = dict(done)
                move_linked(conn, key, url, done)
                db_schema.record_merge(
                    conn, key, "cian_id", gone_url=url, merge_key=key,
                    moved={name: done[name] - before.get(name, 0)
                           for name in done if done[name] != before.get(name, 0)})
            else:
                move_linked(conn, key, url, done)
        for extra in extras:
            done["listings"] += conn.execute(
                "DELETE FROM listings WHERE url=?", (extra["url"],)).rowcount
    conn.commit()
    return done


def report(groups, linked):
    cities = Counter(row["city"] or "<нет города>" for group in groups.values()
                     for row in group[1:])
    print("ДУБЛИ ОБЪЯВЛЕНИЙ ЦИАН: групп %d, лишних строк %d" % (
        len(groups), sum(len(group) - 1 for group in groups.values())))
    for city, count in cities.most_common(10):
        print("  %-22s %5d" % (city, count))
    if linked:
        print("связанных строк переезжает на оставшийся адрес: %s" % ", ".join(
            "%s %d" % (table, linked[table]) for table in LINKED if linked[table]))
    print("ПРИМЕРЫ (лишняя строка -> оставшаяся):")
    for key, group in list(sorted(groups.items()))[:8]:
        for row in group[1:]:
            print("  %s" % row["url"][:96])
        print("    -> %s%s" % (group[0]["url"],
                                "" if group[0]["url"] == key else " (переименовать)"))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Схлопывание дублей ЦИАН (dry-run по умолчанию)")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--apply", action="store_true",
                        help="запись (без флага — только отчёт)")
    parser.add_argument("--no-backup", action="store_true",
                        help="не делать копию базы перед записью")
    parser.add_argument("--backup-dir",
                        default=os.path.join(os.path.dirname(DEFAULT_DB), "backups"))
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db)
    try:
        conn.row_factory = sqlite3.Row
        rules = owner_classifier.load_rules()
        columns = {row[1] for row in conn.execute("PRAGMA table_info(listings)")}
        missing = [name for name in UPDATE_ORDER if name not in columns]
        if missing:
            print("схема базы старее кода: нет колонок %s — сначала запустите "
                  "конвейер (db_schema.ensure)" % ", ".join(missing))
            return 2
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM listings WHERE source='cian'")]
        groups = groups_of(rows)
        linked = Counter()
        for group in groups.values():
            for row in group[1:]:
                linked.update(count_linked(conn, row["url"]))
        report(groups, linked)
        if not groups:
            print("запись не нужна: дублей нет")
            return 0
        if not args.apply:
            print("режим: DRY-RUN (ничего не записано; добавьте --apply)")
            return 0
        if not args.no_backup:
            for path in make_backups(args.db, "", args.backup_dir):
                print("копия: %s" % path)
        done = apply(conn, groups, columns, rules)
        print("база: удалено дублей %d, переименовано в канонический адрес %d; "
              "связанные строки перенесены: %s" % (
                  done["listings"], done["renamed"],
                  ", ".join("%s %d" % (table, done[table]) for table in LINKED
                            if done[table]) or "нет"))
        lost = [(table, done["conflict_" + table]) for table in LINKED
                if done["conflict_" + table]]
        if lost:
            print("удалено вместе с дублем из-за совпадения уникального ключа: %s"
                  % ", ".join("%s %d" % item for item in lost))
        print("готово: %s" % datetime.now().strftime("%Y-%m-%d %H:%M"))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
