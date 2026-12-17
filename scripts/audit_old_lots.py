# -*- coding: utf-8 -*-
"""Аудит старых лотов: сколько в выдаче «собственников» протухло и чего
не хватает в карточках.

    python scripts/audit_old_lots.py          # отчёт по listings.db в корне
    python -c "import sys; sys.path.insert(0, 'scripts'); \
import audit_old_lots as a; print(a.report('backups/x.sqlite', city='Одинцово'))"

Числа — словарь audit(db_path, city=None, stale_days=7). Скрипт только
читает: в нём нет запросов, кроме SELECT, и отсутствующую базу он не
создаёт. Отвечает на три вопроса.
1. Возраст выдачи — собственники (verdict=1 с ценой) по времени обнаружения
   (до 24 ч, 24–48 ч, 2–7, 7–30 суток, старше) и по последней встрече
   парсером: лот, который источник давно не отдаёт, скорее всего продан
   или снят.
2. Старые лоты — не встреченные парсером старше --stale-days суток (7):
   сколько, по городам, сколько с телефоном.
3. Обогащение карточек — доля выдачи с заполненными полями и число дублей
   по адресу (город + нормализованный адрес).
"""
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import metrics

DEFAULT_DB = os.path.join(ROOT, "listings.db")
STALE_DAYS = 7
AGE_BUCKETS = (("до 24 ч", 1), ("24–48 ч", 2), ("2–7 суток", 7),
               ("7–30 суток", 30))
SEEN_BUCKETS = (("до 48 ч", 2), ("2–7 суток", 7))
FIELDS = (("цена", "price"), ("адрес", "address"), ("фото", "photo_url"),
          ("дата публикации", "published_at"),
          ("описание", "description_short"),
          ("площадь", "total_area"), ("жилая", "living_area"),
          ("кухня", "kitchen_area"), ("этаж", "floor_number"),
          ("этажей в доме", "floors_count"), ("год дома", "build_year"),
          ("материал", "building_material"),
          ("балкон", "balconies_count"), ("лоджия", "loggias_count"),
          ("потолки", "ceiling_height"))


def _age_days(value, now):
    moment = metrics.to_utc(value)
    return None if moment is None else (now - moment).total_seconds() / 86400.0


def _bucket(days, buckets, last_label):
    if days is None:
        return "без даты"
    if days < 0:
        return last_label          # дата в будущем — считаем свежим
    for label, limit in buckets:
        if days <= limit:
            return label
    return last_label


def _filled(value):
    return value is not None and str(value).strip() != ""


def visible_rows(conn):
    """Выдача целиком: собственники с ценой (как в webapp.search). В запросе
    только константы; город, если нужен, отсеивается потом, в Python."""
    return conn.execute(
        "SELECT url, city, source, price, phone, address, address_norm, "
        "photo_url, detected_at, last_seen, published_at, description_short, "
        "total_area, living_area, kitchen_area, floor_number, floors_count, "
        "build_year, building_material, balconies_count, loggias_count, "
        "ceiling_height FROM listings "
        "WHERE verdict = 1 AND price IS NOT NULL").fetchall()


def audit(db_path, city=None, now=None, stale_days=STALE_DAYS):
    """Числа аудита — словарь (его же отдаёт --json). Только SELECT: база не
    меняется, отсутствующего файла не создаёт."""
    if not os.path.isfile(db_path):
        raise sqlite3.OperationalError("нет файла базы")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = visible_rows(conn)
        total_db = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    finally:
        conn.close()
    return summarize(rows, total_db, city, now, stale_days,
                     os.path.basename(db_path))


def summarize(rows, total_db, city=None, now=None, stale_days=STALE_DAYS,
              db_name=""):
    """Числа аудита по строкам выдачи — чистая обработка, к базе не ходит.
    Поэтому аргументы командной строки (город) сюда попадают безопасно."""
    now = now or datetime.now(timezone.utc)
    if city:
        rows = [row for row in rows if row["city"] == city]

    age = Counter()
    seen = Counter()
    sources = Counter()
    stale_cities = Counter()
    stale_with_phone = 0
    filled = Counter()
    bare = 0                      # без адреса и без фото
    address_groups = Counter()
    for row in rows:
        age[_bucket(_age_days(row["detected_at"], now), AGE_BUCKETS,
                    "старше 30 суток")] += 1
        seen_days = _age_days(row["last_seen"], now)
        seen[_bucket(seen_days, SEEN_BUCKETS, "старше 7 суток")] += 1
        sources[row["source"] or "—"] += 1
        if seen_days is None or seen_days > stale_days:
            stale_cities[row["city"] or "—"] += 1
            if _filled(row["phone"]):
                stale_with_phone += 1
        has = {name: _filled(row[name]) for _, name in FIELDS}
        for name, ok in has.items():
            filled[name] += 1 if ok else 0
        if not has["address"] and not has["photo_url"]:
            bare += 1
        key = (row["city"], (row["address_norm"] or "").strip().lower())
        if key[1]:
            address_groups[key] += 1

    dupes = [count for count in address_groups.values() if count > 1]
    return {
        "db": db_name, "city": city, "at": now.isoformat(),
        "listings_in_db": total_db, "visible": len(rows),
        "by_source": dict(sources),
        "by_age": {label: age[label] for label in
                   [item[0] for item in AGE_BUCKETS]
                   + ["старше 30 суток", "без даты"]},
        "by_last_seen": {label: seen[label] for label in
                         [item[0] for item in SEEN_BUCKETS]
                         + ["старше 7 суток", "без даты"]},
        "stale_days": stale_days, "stale": sum(stale_cities.values()),
        "stale_with_phone": stale_with_phone,
        "stale_by_city": stale_cities.most_common(10),
        "filled": {label: filled[name] for label, name in FIELDS},
        "bare": bare,
        "address_dupe_groups": len(dupes),
        "address_dupe_lots": sum(dupes),
    }


def _share(part, whole):
    """«100 %» — только когда заполнено всё; иначе число с точностью, при
    которой не округлится до ста (3841 из 3849 — не сто процентов)."""
    if not whole:
        return "0"
    if part == whole:
        return "100 %"
    percent = 100.0 * part / whole
    text = "%.1f" % percent
    if text == "100.0":
        text = "%.2f" % percent
    return "%d (%s %%)" % (part, text)


def format_report(result):
    out = []
    total = result["visible"]
    out.append("Выдача (собственники с ценой%s): %d лотов, в базе всего %d"
               % (", " + result["city"] if result["city"] else "", total,
                  result["listings_in_db"]))
    if not total:
        return "\n".join(out)
    out.append("По источникам: " + ", ".join(
        "%s %d" % item for item in sorted(result["by_source"].items())))
    out.append("Возраст по времени обнаружения:")
    for label, count in result["by_age"].items():
        out.append("  %-17s %s" % (label, _share(count, total)))
    out.append("Последняя встреча парсером:")
    for label, count in result["by_last_seen"].items():
        out.append("  %-17s %s" % (label, _share(count, total)))
    out.append("Старые лоты (не встречены старше %d суток): %s, из них с "
               "телефоном %d" % (result["stale_days"],
                                 _share(result["stale"], total),
                                 result["stale_with_phone"]))
    if result["stale_by_city"]:
        out.append("  по городам: " + ", ".join(
            "%s %d" % item for item in result["stale_by_city"]))
    out.append("Обогащение карточек (сколько лотов с заполненным полем):")
    for label, count in result["filled"].items():
        out.append("  %-17s %s" % (label, _share(count, total)))
    out.append("  без адреса и без фото: %s" % _share(result["bare"], total))
    out.append("Дубли по адресу (город + адрес, пустые не считались): "
               "%d групп, %d лотов" % (result["address_dupe_groups"],
                                       result["address_dupe_lots"]))
    return "\n".join(out)


def report(db_path=DEFAULT_DB, city=None, now=None, stale_days=STALE_DAYS):
    """Текст отчёта по базе (числа — audit)."""
    return format_report(audit(db_path, city=city, now=now,
                               stale_days=stale_days))


if __name__ == "__main__":
    # Без аргументов — listings.db в корне проекта. Другая база или город —
    # вызовом из python -c (пример — в начале файла).
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        print(report())
    except sqlite3.Error as error:
        print("[ОШИБКА] база не читается: %s" % error, file=sys.stderr)
        sys.exit(1)
