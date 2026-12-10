# -*- coding: utf-8 -*-
"""Чистка чужих объявлений в базе и в буфере data/listings.json.

Что удаляется — московские объявления, собранные под именем другого города.
ЦИАН так отвечал на поддомен без своей страницы (Ивантеевка, Егорьевск), а
Яндекс перенаправляет на Москву слоги без своего каталога (Старая Купавна,
Сергиев Посад, Юбилейный). Доказательство — адрес самого объявления: он
называет Москву или её район (geo.foreign_moscow). Объявления без адреса не
трогаются: их принадлежность не доказана, они перечисляются в отчёте.

Что переименовывается — лоты трёх мегаполисов ЦИАН, собранные по неверному
id региона: под «Екатеринбургом» лежала Казань, под «Казанью» — города
Свердловской области, под «Новосибирском» — Санкт-Петербург. Адрес называет
настоящий город-хаб — город лота исправляется, история цен и даты остаются.
Остальное из этих трёх лент в отчёте перечисляется, но не трогается.

База и буфер чистятся согласованно: иначе следующий json_to_db запишет
удалённые лоты обратно из буфера. Запускать, когда конвейер не пишет в базу
и в буфер (на VPS — при остановленном realtor-runner).

    python scripts/clean_pollution.py                  # dry-run: что будет сделано
    python scripts/clean_pollution.py --apply          # запись, с копией базы и буфера
    python scripts/clean_pollution.py --apply --no-backup
"""
import argparse
import gzip
import os
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import db_backup
import jsonstore
from contacts import contacts_of, listing_url
from geo import CITY_REGION, foreign_hub, foreign_moscow, locality_of

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_STORE = os.path.join(ROOT, "data", "listings.json")
# ленты ЦИАН, собиравшиеся по неверному id региона, -> какой город-хаб
# называет адреса их настоящих лотов
MISLABELLED = {"Екатеринбург": "Казань", "Казань": "Екатеринбург",
               "Новосибирск": "Санкт-Петербург"}
# лоты, связанные с объявлением, уходят вместе с ним (таблица -> колонка)
LINKED = (
    ("price_history", "listing_id"),
    ("notify_queue", "url"),
    ("call_log", "listing_id"),
    ("contact_view_log", "listing_id"),
    ("listing_sources", "listing_id"),
    ("raw_listings", "url"),
)
SELECT_SQL = "SELECT url, city, address, verdict, source FROM listings"
TABLE_SQL = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
LISTING_SQL = "DELETE FROM listings WHERE url=?"
LINKED_SQL = {
    "price_history": "DELETE FROM price_history WHERE listing_id=?",
    "notify_queue": "DELETE FROM notify_queue WHERE url=?",
    "call_log": "DELETE FROM call_log WHERE listing_id=?",
    "contact_view_log": "DELETE FROM contact_view_log WHERE listing_id=?",
    "listing_sources": "DELETE FROM listing_sources WHERE listing_id=?",
    "raw_listings": "DELETE FROM raw_listings WHERE url=?",
}
RELABEL_SQL = "UPDATE listings SET city=?, region=? WHERE url=?"


def verdict_of(city, address):
    """(чужой город — удалить, настоящий город — переименовать)."""
    moscow = foreign_moscow(address, city)
    if moscow:
        return moscow, ""
    real = MISLABELLED.get(city)
    if real and foreign_hub(address, city) == real:
        return "", real
    return "", ""


def scan(rows):
    """rows: (url, город, адрес, вердикт, источник) -> что удалить: url ->
    (источник, город, вердикт); что переименовать: url -> город; без адреса
    в городах, чей каталог оказался Москвой; другой город под чужим именем;
    что осталось в перепутанных лентах ЦИАН."""
    delete, relabel, other, leftover = {}, {}, Counter(), Counter()
    groups = {}
    for url, city, address, verdict, source in rows:
        # по группе (источник, город): Москва, адрес называет город, без адреса
        group = groups.setdefault((source, city), [0, 0, 0])
        place = locality_of(address)
        foreign, real = verdict_of(city, address)
        if foreign:
            delete[url] = (source, city, verdict)
            group[0] += 1
            group[1] += 1
            continue
        if real:
            relabel[url] = real
        elif city in MISLABELLED and source == "cian":
            leftover[(city, place or "<адрес не называет город>")] += 1
        else:
            hub = foreign_hub(address, city)
            if hub:
                other[(source, city, hub)] += 1
        group[1 if place else 2] += 1
    # без адреса — там, где Москва составляет не меньше половины адресов:
    # каталог города оказался Москвой (Старая Купавна, Сергиев Посад)
    likely = Counter({key: counts[2] for key, counts in groups.items()
                      if counts[0] >= 10 and counts[0] * 2 >= counts[1] and counts[2]})
    return delete, relabel, likely, other, leftover


def db_rows(conn):
    return [(row[0], row[1] or "", row[2] or "", row[3], row[4] or "")
            for row in conn.execute(SELECT_SQL)]


def store_rows(data):
    """(url, город, адрес, вердикт, источник) по записям буфера и url записи."""
    rows, url_of = [], {}
    for lid, rec in (data.get("listings") or {}).items():
        rec = rec if isinstance(rec, dict) else {}
        url = listing_url(lid, rec)
        url_of[lid] = url
        source = rec.get("source") or ("yandex" if str(lid).startswith("y_") else "cian")
        rows.append((url, rec.get("city") or "", contacts_of(rec)[2] or "", None, source))
    return rows, url_of


def has_table(conn, table):
    return conn.execute(TABLE_SQL, (table,)).fetchone() is not None


def apply_db(conn, delete, relabel):
    """Одной транзакцией: связанные строки, сами лоты, переименования."""
    done = Counter()
    for url in delete:
        for table, _ in LINKED:
            if has_table(conn, table):
                done[table] += conn.execute(LINKED_SQL[table], (url,)).rowcount
        done["listings"] += conn.execute(LISTING_SQL, (url,)).rowcount
    for url, real in relabel.items():
        done["relabelled"] += conn.execute(
            RELABEL_SQL, (real, CITY_REGION.get(real, ""), url)).rowcount
    conn.commit()
    return done


def apply_store(data, url_of, delete, relabel):
    """Удаляет записи буфера по url и исправляет город записи."""
    listings = data.get("listings") or {}
    done = Counter()
    for lid in [lid for lid, url in url_of.items() if url in delete]:
        listings.pop(lid, None)
        done["listings"] += 1
    for lid, url in url_of.items():
        rec = listings.get(lid)
        if url in relabel and isinstance(rec, dict):
            rec["city"] = relabel[url]
            done["relabelled"] += 1
    owners = data.get("owners")
    if isinstance(owners, list):
        kept = [lid for lid in owners if lid in listings]
        done["owners"] = len(owners) - len(kept)
        data["owners"] = kept
    return done


def make_backups(db_path, store_path, backup_dir):
    """Копия базы (restore-проверка) и сжатая копия буфера; их пути."""
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    db_copy = os.path.join(backup_dir, "listings_backup_pre-clean-%s.sqlite" % stamp)
    db_backup.backup(db_path, db_copy)
    if not db_backup.verify(db_path, db_copy):
        raise RuntimeError("копия базы не прошла restore-проверку: %s" % db_copy)
    made = [db_copy]
    if store_path:
        store_copy = os.path.join(backup_dir, "listings_store_pre-clean-%s.json.gz" % stamp)
        with open(store_path, "rb") as source, gzip.open(store_copy, "wb") as target:
            shutil.copyfileobj(source, target)
        made.append(store_copy)
    return made


def report(delete, relabel, likely, other, leftover, verb):
    groups, owners = Counter(), Counter()
    for source, city, verdict in delete.values():
        groups[(source, city)] += 1
        if verdict == 1:
            owners[(source, city)] += 1
    print("МОСКВА ПОД ЧУЖИМ ГОРОДОМ (%s):" % verb)
    for (source, city), n in groups.most_common():
        print("  %-7s %-18s %5d   из них собственники: %d" % (
            source, city, n, owners[(source, city)]))
    print("  итого: %d" % len(delete))
    print("ПЕРЕПУТАННЫЕ МЕГАПОЛИСЫ ЦИАН (%s):" % (
        "город исправляется" if verb == "удаляются" else "город будет исправлен"))
    for real, n in Counter(relabel.values()).most_common():
        wrong = [city for city, hub in MISLABELLED.items() if hub == real]
        print("  %s -> %s: %d" % (", ".join(wrong), real, n))
    if other:
        print("ДРУГОЙ ГОРОД ПОД ЧУЖИМ ИМЕНЕМ — не Москва, не трогаются:")
        for (source, city, hub), n in other.most_common(8):
            print("  %-7s %-16s а по адресу %s: %5d" % (source, city, hub, n))
    if leftover:
        print("ОСТАЛИСЬ В ПЕРЕПУТАННЫХ ЛЕНТАХ ЦИАН (не трогаются; адрес называет другой город):")
        for (city, place), n in leftover.most_common(8):
            print("  %-14s %-40s %5d" % (city, place[:40], n))
    if likely:
        print("БЕЗ АДРЕСА в городах, чей каталог оказался Москвой, — оставлены "
              "(принадлежность не доказана):")
        for (source, city), n in likely.most_common(12):
            print("  %-7s %-18s %5d" % (source, city, n))
        print("  итого: %d" % sum(likely.values()))


def merge(db_result, store_result):
    """База и буфер — одними множествами: что удалено в одном, уходит и в другом."""
    db_delete, db_relabel = db_result[0], db_result[1]
    delete, relabel = dict(db_delete), dict(db_relabel)
    for url, info in store_result[0].items():
        delete.setdefault(url, info)
    for url, real in store_result[1].items():
        relabel.setdefault(url, real)
    return delete, {url: real for url, real in relabel.items() if url not in delete}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Чистка чужих объявлений (dry-run по умолчанию)")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--store", default=DEFAULT_STORE)
    parser.add_argument("--skip-store", action="store_true", help="не трогать буфер")
    parser.add_argument("--apply", action="store_true", help="запись (без флага — только отчёт)")
    parser.add_argument("--no-backup", action="store_true", help="не делать копии перед записью")
    parser.add_argument("--backup-dir", default=os.path.join(os.path.dirname(DEFAULT_DB), "backups"))
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db)
    try:
        db_result = scan(db_rows(conn))
        data, url_of, store_path = None, {}, ""
        store_result = ({}, {}, Counter(), Counter(), Counter())
        if not args.skip_store:
            if not os.path.exists(args.store):
                print("буфер не найден, чистится только база: %s" % args.store)
            else:
                store_path = args.store
                data = jsonstore.load_store(store_path, print)
                if "listings" not in data:
                    data = {"listings": data, "owners": []}
                rows, url_of = store_rows(data)
                store_result = scan(rows)
        delete, relabel = merge(db_result, store_result)

        report(delete, relabel, db_result[2] + store_result[2],
               db_result[3] + store_result[3], db_result[4] + store_result[4],
               "удаляются" if args.apply else "будут удалены")
        if not args.apply:
            print("режим: DRY-RUN (ничего не записано; добавьте --apply)")
            return 0
        if not delete and not relabel:
            print("запись не нужна: чужих объявлений нет")
            return 0

        if not args.no_backup:
            for path in make_backups(args.db, store_path, args.backup_dir):
                print("копия: %s" % path)
        done = apply_db(conn, delete, relabel)
        print("база: удалено лотов %d (связанных строк: %s), переименовано %d" % (
            done["listings"],
            ", ".join("%s %d" % (table, done[table]) for table, _ in LINKED if done[table])
            or "нет",
            done["relabelled"]))
        if data is not None:
            store_done = apply_store(data, url_of, delete, relabel)
            jsonstore.dump_atomic(store_path, data, indent=1)
            print("буфер: удалено записей %d (меток собственника %d), переименовано %d" % (
                store_done["listings"], store_done["owners"], store_done["relabelled"]))
        print("готово: %s" % datetime.now().strftime("%Y-%m-%d %H:%M"))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
