# -*- coding: utf-8 -*-
"""Конвертер v3: ЦИАН через owners+raw, Яндекс через поля записи, метки не понижаются.

Контакты (phone / phone_is_calltracking / address / photo_url) берутся из contacts.py:
только то, что реально есть в оффере, иначе None. Новые значения не затирают
уже известные: в JSON не всегда полный raw, а база уже может быть богаче.
"""
import json
import sqlite3
from datetime import datetime, timezone

from contacts import contacts_of, listing_url
import db_schema
from enrich import ENRICH_COLUMNS, enrich
from geo import normalize
import owner_classifier


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


BASE_COLUMNS = ("url", "city", "region", "title", "price", "rooms", "area",
                "author_type", "is_owner", "first_seen", "last_seen",
                "price_dropped", "agent_risk", "floor", "floors_total",
                "source", "published_at", "detected_at", "sent_at",
                "phone", "phone_is_calltracking", "address", "photo_url")

# Поля, где пустое новое значение не затирает известное: обогащение и
# last_seen (ЦИАН ставит его только с 01.12.2026 — TASK.md п. 1).
KEEP_KNOWN = ("last_seen",) + ENRICH_COLUMNS

_UPSERT_COLUMNS = list(BASE_COLUMNS) + list(ENRICH_COLUMNS)
UPSERT_SQL = (
    "INSERT INTO listings (%s) VALUES (%s) "
    "ON CONFLICT(url) DO UPDATE SET %s" % (
        ", ".join(_UPSERT_COLUMNS),
        ", ".join("?" * len(_UPSERT_COLUMNS)),
        ", ".join(
            ["%s=excluded.%s" % (name, name) for name in BASE_COLUMNS
             if name not in ("url", "last_seen")]
            + ["%s=COALESCE(excluded.%s, %s)" % (name, name, name)
               for name in KEEP_KNOWN])))


def hours_since(iso_text):
    """Сколько часов прошло с ISO-метки. Невалидная метка -> None."""
    try:
        moment = datetime.fromisoformat(str(iso_text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds() / 3600.0

STORE_PATH = "data/listings.json"
DB_PATH = "listings.db"


def load_store(path=None):
    """Запись парсеров -> (listings, owners). Читается только при запуске
    скрипта: импорт модуля ничего не читает и не пишет (проверки preflight,
    тесты на чистом клоне)."""
    with open(path or STORE_PATH, encoding="utf-8") as handle:
        data = json.load(handle)
    listings = data.get("listings", data)
    owners = set(data.get("owners", []))
    return listings, owners


def ensure_legacy_schema(conn):
    """Таблица listings, если её ещё нет, и колонки, которых нет в старых базах."""
    # Если таблицы нет — создать (для первого запуска в Actions)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS listings (
        url TEXT PRIMARY KEY,
        city TEXT,
        region TEXT,
        title TEXT,
        price REAL,
        rooms INTEGER,
        area REAL,
        author_type TEXT,
        is_owner INTEGER DEFAULT 0,
        first_seen TEXT,
        last_seen TEXT,
        price_dropped INTEGER DEFAULT 0,
        agent_risk INTEGER DEFAULT 0,
        floor INTEGER,
        floors_total INTEGER,
        source TEXT,
        published_at TEXT,
        detected_at TEXT,
        sent_at TEXT,
        phone TEXT,
        phone_is_calltracking INTEGER,
        address TEXT,
        photo_url TEXT
    )
    """)
    conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(listings)")]
    # Тексты миграций — только из этого справочника (DDL в SQLite не
    # параметризуется): в execute() попадает готовая строка, а не имя колонки.
    migrations = {
        extra: "ALTER TABLE listings ADD COLUMN %s" % extra
        for extra in ("floors_total", "source", "region", "phone",
                      "phone_is_calltracking", "address", "photo_url")}
    for name, statement in migrations.items():
        if name not in cols:
            conn.execute(statement)

    # A4: метрики появления объявлений в конвейере (idempotent)
    db_schema.ensure(conn)


def dig(d, path):
    cur = d
    for p in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def num(v, cast=int):
    try:
        return cast(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def convert(conn, listings, owners, focus=None):
    """Загрузка лотов в listings, история цены, пересчёт вердиктов.

    Печатает сводку прогоном и возвращает её же словарём.

    focus — подмножество listings (те же объекты записей), которое нужно
    записать прямо сейчас, не дожидаясь конца цикла: runner.fast_enter, новый
    лот горячего города идёт в базу сразу после опроса (24.12.2026). Пишутся
    и пересчитываются только записи focus, а статистика классификатора
    считается по всему listings — вердикт тот же, что даст полная конвертация
    в конце цикла. Сводки по всей таблице при focus не считаются.
    """
    to_write = listings if focus is None else focus
    new_cnt = upd_cnt = own_cnt = ph_cnt = 0
    now_iso = utc_now_iso()
    for lid, rec in to_write.items():
        rec = rec or {}
        raw = rec.get("raw") or {}
        # ключ строки — канонический адрес (contacts.canonical_url): адрес
        # объявления с поддоменом города или параметром поиска не создаёт
        # вторую строку того же лота
        url = listing_url(lid, rec)
        old = conn.execute(
            "SELECT price, first_seen, price_dropped, is_owner, agent_risk, "
            "detected_at, sent_at, published_at, phone, phone_is_calltracking, "
            "address, photo_url "
            "FROM listings WHERE url=?", (url,)).fetchone()

        price = num(rec.get("price") or dig(raw, "price") or dig(raw, "bargainTerms.price"))
        rooms = num(rec.get("rooms") or rec.get("roomsTotal") or raw.get("roomsCount"))
        area = num(rec.get("area") or raw.get("totalArea"), float)
        floor = num(rec.get("floor") or raw.get("floorNumber"))
        ftot = num(rec.get("floors_total") or raw.get("floorsTotal"))

        if str(lid).startswith("y_"):
            computed_owner = 1 if rec.get("is_owner") else 0
        else:
            computed_owner = 1 if lid in owners else 0
        is_owner = 1 if (computed_owner or (old and old[3])) else 0

        risk = max(num(rec.get("agent_risk")) or 0, (old[4] or 0) if old else 0)
        author_type = (raw.get("userType") or rec.get("author_type")
                       or ("собственник" if is_owner else "") or None)
        source = rec.get("source") or ("yandex" if str(lid).startswith("y_") else "cian")

        dropped = 0
        if old:
            if old[0] and price and price < old[0]:
                dropped = 1
            elif old[2]:
                dropped = old[2]
        first_seen = old[1] if old else rec.get("first_seen")
        # A4: времени конвеера — у новых отмечаем, у старых сохраняем
        if old:
            detected_at = old[5]
            sent_at = old[6]
            published_at = old[7] or rec.get("published")
        else:
            detected_at = utc_now_iso()
            sent_at = None
            published_at = rec.get("published")

        city, region = normalize(rec.get("city"))

        # Контакты: новое значение или уже известное (JSON не всегда полнее базы).
        phone, ct, address, photo = contacts_of(rec)
        if old:
            phone = phone or old[8]
            ct = old[9] if ct is None else ct
            address = address or old[10]
            photo = photo or old[11]
        # Флаг коллтрекинга осмыслен только при наличии номера.
        if not phone:
            ct = None

        # UPSERT, а не INSERT OR REPLACE: REPLACE удаляет строку и обнуляет
        # колонки, которых нет в списке. DO UPDATE трогает только перечисленные
        # поля и сохраняет остальное. Обогащение поиска (площади, этаж, флаги
        # собственника, описание) идёт тем же прогоном — раньше его заполнял
        # только ручной scripts/backfill_enrich.py, и новые лоты стояли пустые.
        rich = enrich(lid, rec)
        conn.execute(
            UPSERT_SQL,
            (url, city, region,
             (rec.get("address") or (rec.get("description") or "")[:80] or "")[:120],
             price, rooms, area, author_type, is_owner,
             first_seen, rec.get("last_seen"), dropped, risk, floor, ftot, source,
             published_at, detected_at, sent_at,
             phone, ct, address, photo)
            + tuple(rich[name] for name in ENRICH_COLUMNS))

        # Динамика цены: точка, если цена изменилась или прошло больше 24 часов.
        if price is not None:
            last = conn.execute(
                "SELECT price, captured_at FROM price_history WHERE listing_id=? "
                "ORDER BY captured_at DESC LIMIT 1", (url,)).fetchone()
            hours = hours_since(last[1]) if last else None
            if last is None or last[0] != price or hours is None or hours > 24:
                before = conn.total_changes
                conn.execute(
                    "INSERT OR IGNORE INTO price_history "
                    "(listing_id, price, captured_at) VALUES (?,?,?)",
                    (url, price, now_iso))
                if conn.total_changes > before:
                    ph_cnt += 1

        if old:
            upd_cnt += 1
        else:
            new_cnt += 1
        if is_owner:
            own_cnt += 1

    conn.commit()

    # F2: вердикт — функция от доказательств, а не разовая метка. Пересчитываем
    # все строки: данные лота меняются между прогонами («только id» -> полный
    # оффер и обратно), и вердикт по старым данным протухает. Сильные признаки
    # классификатор не забывает, метку человека не трогает.
    scope = None if focus is None else [
        listing_url(lid, rec) for lid, rec in to_write.items()]
    verdict_stats = owner_classifier.run(conn, listings, apply=True,
                                         only_urls=scope)
    print("verdict: проверено=%d, обновлено=%d (1=%d, 2=%d, -1=%d)" % (
        verdict_stats["total"], verdict_stats["updated"],
        verdict_stats["verdicts"][1], verdict_stats["verdicts"][2],
        verdict_stats["verdicts"][-1]))
    if verdict_stats["changes"]:
        print("verdict переходы: " + ", ".join(
            "%s=%d" % item for item in sorted(verdict_stats["changes"].items())))
    if focus is not None:
        return {"new": new_cnt, "updated": upd_cnt, "total": None,
                "owners": None, "price_points": ph_cnt,
                "verdicts": dict(verdict_stats["verdicts"])}

    total = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    own_total = conn.execute("SELECT COUNT(*) FROM listings WHERE is_owner=1").fetchone()[0]
    fl_total = conn.execute("SELECT COUNT(*) FROM listings WHERE floor IS NOT NULL").fetchone()[0]
    print("ИТОГ: новых=%d, обновлено=%d, всего=%d, is_owner=1=%d, с этажом=%d, точек цены=%d" %
          (new_cnt, upd_cnt, total, own_total, fl_total, ph_cnt))

    for src in ("yandex", "cian"):
        r = conn.execute(
            "SELECT COUNT(*), SUM(price IS NOT NULL), SUM(rooms IS NOT NULL), "
            "SUM(floor IS NOT NULL), SUM(is_owner=1) FROM listings WHERE source=?", (src,)).fetchone()
        print("%s: всего=%s, с ценой=%s, с комнатами=%s, с этажом=%s, частников=%s" %
              (src, r[0], r[1], r[2], r[3], r[4]))
        c = conn.execute(
            "SELECT SUM(phone IS NOT NULL), SUM(phone_is_calltracking=1), "
            "SUM(address IS NOT NULL), SUM(photo_url IS NOT NULL) "
            "FROM listings WHERE source=?", (src,)).fetchone()
        print("%s: телефоны=%s, коллтрекинг=%s, адреса=%s, фото=%s" %
              (src, c[0] or 0, c[1] or 0, c[2] or 0, c[3] or 0))
    return {"new": new_cnt, "updated": upd_cnt, "total": total,
            "owners": own_total, "price_points": ph_cnt,
            "verdicts": dict(verdict_stats["verdicts"])}


def main():
    listings, owners = load_store()
    print("owners в json: %d" % len(owners))
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_legacy_schema(conn)
        return convert(conn, listings, owners)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
