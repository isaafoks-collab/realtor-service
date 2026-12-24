# -*- coding: utf-8 -*-
"""Схема БД Волны 3: метрики скорости (A4) и ночная очередь уведомлений (A5).

- listings: published_at (со площадки), detected_at (увидели мы),
  sent_at (отправили риэлтору) — считаются конвертером и отправкой;
- notify_queue: уведомления между 23:00 и 07:00 МСК копятся до утра,
  одно объявление — одна запись (partial unique index по URL);
- journal_mode=WAL — безопасная запись при параллельных процессах.
Миграция идемпотентна. Перед первой миграцией — бэкап (F2):
python db_backup.py listings.db data/listings_backup.sqlite
На пустом сервере создаёт таблицу listings с полной текущей схемой.
"""
import json
import sqlite3
from datetime import datetime, timezone

LISTINGS_METRICS = ("published_at", "detected_at", "sent_at")

# Контакты лота (добавлены в конвертер контактов):
# phone — опубликованный номер (+7XXXXXXXXXX); phone_is_calltracking — 1/0,
# если в оффере есть isCalltrackingEnabled и номер есть, иначе NULL;
# address — структурный адрес (geo.userInput / geocoderAddress);
# photo_url — главное фото. Пустое поле = NULL, данные не выдумываются.
LISTINGS_CONTACTS = (
    "phone TEXT",
    "phone_is_calltracking INTEGER",
    "address TEXT",
    "photo_url TEXT",
)

# Обогащение карточки поиска (цены/дом/состояние). Заполняется
# scripts/backfill_enrich.py; пустое значение = NULL, не выдумываем.
LISTINGS_SEARCH = (
    "total_area REAL",
    "living_area REAL",
    "kitchen_area REAL",
    "floor_number INTEGER",
    "floors_count INTEGER",
    "build_year INTEGER",
    "building_material TEXT",
    "balconies_count INTEGER",
    "loggias_count INTEGER",
    "ceiling_height REAL",
    "is_by_homeowner INTEGER",
    "is_calltracking_enabled INTEGER",
    "description_short TEXT",
    "condition_notes TEXT",
    "newbuilding_status TEXT",
    "deal_flags TEXT",
)

# Гильотина владельца (F1): verdict=1 собственник, 2 агент/агентство,
# -1 недостаточно данных. verdict_rules — какие правила сработали.
LISTINGS_VERDICT = (
    "verdict INTEGER",
    "verdict_rules TEXT",
)

# Мультиисточники и дедуп (F2): кадастровый номер и нормализованный адрес —
# ключи слияния; phone_source показывает, откуда взят телефон
# (social > direct > calltracking).
LISTINGS_MULTISOURCE = (
    "cadastral_number TEXT",
    "address_norm TEXT",
    "phone_source TEXT",
)

# Жизненный цикл лота (09.12.2026): activated_at — последнее поднятие или
# обновление объявления (у ЦИАН addedTimestamp). Для нового объявления
# совпадает с датой создания, для старого — собственник поднял его снова:
# так «вторая волна» отличается от свежих лотов.
LISTINGS_LIFECYCLE = (
    "activated_at TEXT",
)

# Та же тройка колонок (LISTINGS_METRICS) в виде объявлений для миграции;
# тест сверяет её с LISTINGS_METRICS.
LISTINGS_METRICS_DECL = (
    "published_at TEXT",
    "detected_at TEXT",
    "sent_at TEXT",
)

RAW_LISTINGS_SQL = (
    "CREATE TABLE IF NOT EXISTS raw_listings ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " source TEXT NOT NULL,"
    " source_id TEXT NOT NULL,"
    " city TEXT,"
    " address TEXT,"
    " price REAL,"
    " rooms TEXT,"
    " area REAL,"
    " phone TEXT,"
    " is_owner_hint INTEGER,"
    " description TEXT,"
    " url TEXT,"
    " photos TEXT,"
    " published_at TEXT,"
    " raw_json TEXT,"
    " cadastral_number TEXT,"
    " address_norm TEXT,"
    " phone_norm TEXT,"
    " author_type TEXT,"
    " agent_risk INTEGER,"
    " is_by_homeowner INTEGER,"
    " is_calltracking_enabled INTEGER,"
    " phone_is_calltracking INTEGER,"
    " fetched_at TEXT NOT NULL,"
    " UNIQUE(source, source_id)"
    ")"
)

LISTING_SOURCES_SQL = (
    "CREATE TABLE IF NOT EXISTS listing_sources ("
    " listing_id TEXT NOT NULL,"
    " source TEXT NOT NULL,"
    " source_id TEXT NOT NULL,"
    " first_seen TEXT NOT NULL,"
    " last_seen TEXT NOT NULL,"
    " UNIQUE(source, source_id)"
    ")"
)

RAW_LISTINGS_EXTRA = (
    "author_type TEXT",
    "agent_risk INTEGER",
    "is_by_homeowner INTEGER",
    "is_calltracking_enabled INTEGER",
    "phone_is_calltracking INTEGER",
)

SOURCE_HEALTH_SQL = (
    "CREATE TABLE IF NOT EXISTS source_health ("
    " source TEXT PRIMARY KEY,"
    " status TEXT,"
    " last_error TEXT,"
    " success_count INTEGER DEFAULT 0,"
    " failure_count INTEGER DEFAULT 0,"
    " last_success_at TEXT,"
    " last_attempt_at TEXT,"
    " notes TEXT"
    ")"
)

# Журнал слияний (17.12.2026): какая карточка слита в какой лот, когда и по
# какому ключу. Пишут sources/dedup.py (сбор источников) и
# scripts/merge_cian_duplicates.py (схлопывание строк). Отказ по правилу
# «разные квартиры не склеивать» — тоже строка (reason = refused_apartment):
# так видно, что правило сработало. Журнал только растёт, ничего не удаляет.
CLUSTER_MERGES_SQL = (
    "CREATE TABLE IF NOT EXISTS cluster_merges ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " at TEXT NOT NULL,"
    " keep_url TEXT NOT NULL,"
    " gone_url TEXT,"
    " source TEXT,"
    " source_id TEXT,"
    " reason TEXT NOT NULL,"
    " merge_key TEXT,"
    " moved TEXT"
    ")"
)
CLUSTER_MERGES_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_cluster_merges_keep "
    "ON cluster_merges(keep_url)"
)
# Время публикации с площадки (23.12.2026): отбор «опубликовано за сутки»
# и сортировки по новизне объявления идут по published_at.
LISTINGS_PUBLISHED_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_listings_published_at "
    "ON listings(published_at)"
)
# Телефон (24.12.2026): «сколько лотов с этим номером» для классификатора
# считается по индексу, а не по обходу всей таблицы — быстрый вход горячего
# города (runner.fast_enter) делает это в каждом цикле.
LISTINGS_PHONE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_listings_phone "
    "ON listings(phone)"
)
# Возраст лота (24.12.2026): лента /live отбирает собственников города по
# времени публикации, а если его нет — по времени обнаружения. Без индекса
# это обход таблицы (четверть лотов в базе без даты публикации).
LISTINGS_AGE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_listings_city_age "
    "ON listings(city, COALESCE(published_at, detected_at))"
)

# Инциденты источника (F2): лот-агент дошёл до выдачи собственников, мастер
# пометил его после звонка (mark_call.py). Счётчики сбора (success/failure)
# не трогаем: источник собрался нормально, «пал» фильтр.
SOURCE_HEALTH_EXTRA = (
    "incident_count INTEGER DEFAULT 0",
    "last_incident_at TEXT",
    "last_incident TEXT",
)

PRICE_HISTORY_SQL = (
    "CREATE TABLE IF NOT EXISTS price_history ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " listing_id TEXT NOT NULL,"
    " price REAL NOT NULL,"
    " captured_at TEXT NOT NULL,"
    " UNIQUE(listing_id, captured_at)"
    ")"
)
PRICE_HISTORY_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_price_history_listing "
    "ON price_history(listing_id)"
)

# «Первый звонок» (F6): итоги звонков риэлтора по лотам Mini App. result —
# owner | agent | no_answer; NULL — звонок начат, итога нет. Итог «агент»
# дополнительно вызывает mark_call (verdict=2, инцидент в source_health).
CALL_LOG_SQL = (
    "CREATE TABLE IF NOT EXISTS call_log ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " listing_id TEXT NOT NULL,"
    " user_id TEXT NOT NULL,"
    " called_at TEXT NOT NULL,"
    " result TEXT,"
    " result_at TEXT,"
    " note TEXT"
    ")"
)
CALL_LOG_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_call_log_listing "
    "ON call_log(listing_id)"
)

# Контакт собственника из заявки (план B, G3): каждое раскрытие номера в
# Mini App — кто, когда, по какой заявке. Сам номер в журнал не пишем —
# он есть в заявке (warm_leads.leads).
CONTACT_VIEW_LOG_SQL = (
    "CREATE TABLE IF NOT EXISTS contact_view_log ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " listing_id TEXT NOT NULL,"
    " lead_id INTEGER NOT NULL,"
    " user_id TEXT NOT NULL,"
    " viewed_at TEXT NOT NULL"
    ")"
)

_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS listings ("
    " url TEXT PRIMARY KEY,"
    " city TEXT,"
    " title TEXT,"
    " price INTEGER,"
    " rooms TEXT,"
    " area REAL,"
    " author_type TEXT,"
    " is_owner INTEGER,"
    " first_seen TEXT,"
    " last_seen TEXT,"
    " price_dropped INTEGER DEFAULT 0,"
    " agent_risk INTEGER,"
    " floor INTEGER,"
    " floors_total INTEGER,"
    " source TEXT,"
    " region TEXT,"
    " published_at TEXT,"
    " detected_at TEXT,"
    " sent_at TEXT,"
    " phone TEXT,"
    " phone_is_calltracking INTEGER,"
    " address TEXT,"
    " photo_url TEXT,"
    " total_area REAL,"
    " living_area REAL,"
    " kitchen_area REAL,"
    " floor_number INTEGER,"
    " floors_count INTEGER,"
    " build_year INTEGER,"
    " building_material TEXT,"
    " balconies_count INTEGER,"
    " loggias_count INTEGER,"
    " ceiling_height REAL,"
    " is_by_homeowner INTEGER,"
    " is_calltracking_enabled INTEGER,"
    " description_short TEXT,"
    " condition_notes TEXT,"
    " newbuilding_status TEXT,"
    " deal_flags TEXT,"
    " verdict INTEGER,"
    " verdict_rules TEXT,"
    " cadastral_number TEXT,"
    " address_norm TEXT,"
    " phone_source TEXT"
    ")"
)

# Тексты миграций собираются один раз при импорте и только из справочников
# колонок этого модуля (DDL в SQLite не параметризуется): в execute() попадает
# готовая строка из словаря, а не имя колонки.
LISTINGS_MIGRATIONS = {
    decl.split()[0]: "ALTER TABLE listings ADD COLUMN %s" % decl
    for decl in (LISTINGS_METRICS_DECL + LISTINGS_CONTACTS + LISTINGS_SEARCH
                 + LISTINGS_VERDICT + LISTINGS_MULTISOURCE + LISTINGS_LIFECYCLE)}
RAW_LISTINGS_MIGRATIONS = {
    decl.split()[0]: "ALTER TABLE raw_listings ADD COLUMN %s" % decl
    for decl in RAW_LISTINGS_EXTRA}
SOURCE_HEALTH_MIGRATIONS = {
    decl.split()[0]: "ALTER TABLE source_health ADD COLUMN %s" % decl
    for decl in SOURCE_HEALTH_EXTRA}


def ensure(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(listings)")]
    if not cols:
        conn.execute(_TABLE_SQL)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(listings)")]
    for name, statement in LISTINGS_MIGRATIONS.items():
        if name not in cols:
            conn.execute(statement)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_listings_verdict "
        "ON listings(verdict)")
    conn.execute(RAW_LISTINGS_SQL)
    raw_cols = [r[1] for r in conn.execute("PRAGMA table_info(raw_listings)")]
    for name, statement in RAW_LISTINGS_MIGRATIONS.items():
        if name not in raw_cols:
            conn.execute(statement)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_listings_source "
        "ON raw_listings(source)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_listings_cadastral "
        "ON raw_listings(cadastral_number)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_listings_address "
        "ON raw_listings(address_norm)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_listings_phone "
        "ON raw_listings(phone_norm)")
    conn.execute(LISTING_SOURCES_SQL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_listing_sources_listing "
        "ON listing_sources(listing_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_listing_sources_source "
        "ON listing_sources(source)")
    conn.execute(SOURCE_HEALTH_SQL)
    health_cols = [r[1] for r in conn.execute(
        "PRAGMA table_info(source_health)")]
    for name, statement in SOURCE_HEALTH_MIGRATIONS.items():
        if name not in health_cols:
            conn.execute(statement)
    conn.execute(PRICE_HISTORY_SQL)
    conn.execute(PRICE_HISTORY_INDEX_SQL)
    conn.execute(CALL_LOG_SQL)
    conn.execute(CALL_LOG_INDEX_SQL)
    conn.execute(CONTACT_VIEW_LOG_SQL)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notify_queue ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " url TEXT NOT NULL,"
        " category TEXT,"
        " chat_id TEXT,"
        " created_at TEXT NOT NULL,"
        " delivered_at TEXT"
        ")")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_notify_queue_pending "
        "ON notify_queue (url) WHERE delivered_at IS NULL")
    conn.execute(CLUSTER_MERGES_SQL)
    conn.execute(CLUSTER_MERGES_INDEX_SQL)
    conn.execute("PRAGMA journal_mode=WAL")
    # synchronous=NORMAL (23.12.2026, блок «Диск и быстрые победы»): в WAL
    # транзакция не ждёт fsync при каждом commit — на медленном диске VPS это
    # лишние ожидания. Гарантия слабее только при отказе питания или сбое ОС:
    # теряются последние commit'ы, целостность базы не страдает; данные
    # пересобираются каждым циклом. Действует на соединение, поэтому стоит
    # здесь: ensure открывает перед записью каждый писатель.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(LISTINGS_PUBLISHED_INDEX_SQL)
    conn.execute(LISTINGS_PHONE_INDEX_SQL)
    conn.execute(LISTINGS_AGE_INDEX_SQL)
    conn.commit()
    return True


def record_merge(conn, keep_url, reason, gone_url=None, source=None,
                 source_id=None, merge_key=None, moved=None, at=None):
    """Строка журнала слияний cluster_merges. Не мешает слиянию: таблицы нет
    (база, которую не прогоняли через ensure) — создаём её и пишем.

    keep_url — лот, в который слита карточка (для отказа — лот-кандидат,
    который устоял); gone_url — удалённая строка дубля; moved — словарь
    «таблица: сколько связанных строк перевезли».
    """
    stamp = at or datetime.now(timezone.utc).isoformat()
    payload = (json.dumps(moved, ensure_ascii=False, sort_keys=True)
               if moved else None)
    values = (stamp, keep_url, gone_url, source, source_id, reason,
              merge_key, payload)

    def insert():
        conn.execute(
            "INSERT INTO cluster_merges (at, keep_url, gone_url, source, "
            "source_id, reason, merge_key, moved) VALUES (?,?,?,?,?,?,?,?)",
            values)

    try:
        insert()
    except sqlite3.OperationalError:
        conn.execute(CLUSTER_MERGES_SQL)
        conn.execute(CLUSTER_MERGES_INDEX_SQL)
        insert()


def queue_notice(conn, url, category, chat_id, created_at):
    """В очередь ночных уведомлений. Дубль (тот же URL жив в очереди) —
    молча пропускается. Возвращает True, если запись добавлена."""
    try:
        conn.execute(
            "INSERT INTO notify_queue (url, category, chat_id, created_at) "
            "VALUES (?,?,?,?)", (url, category, chat_id, created_at))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def pending(conn, limit=200):
    return conn.execute(
        "SELECT id, url, category, chat_id, created_at FROM notify_queue "
        "WHERE delivered_at IS NULL ORDER BY id LIMIT ?", (limit,)).fetchall()


def mark_delivered(conn, ids, delivered_at):
    for qid in ids:
        conn.execute(
            "UPDATE notify_queue SET delivered_at=? WHERE id=?",
            (delivered_at, qid))
    conn.commit()


def record_incident(conn, source, text, at):
    """Инцидент источника в source_health: +1 к счётчику, последний — в
    last_incident. Строки источника ещё нет (его не собирал F2) — создаём."""
    exists = conn.execute("SELECT 1 FROM source_health WHERE source=?",
                          (source,)).fetchone()
    if exists:
        conn.execute(
            "UPDATE source_health SET incident_count=incident_count+1, "
            "last_incident_at=?, last_incident=? WHERE source=?",
            (at, text, source))
    else:
        conn.execute(
            "INSERT INTO source_health "
            "(source, incident_count, last_incident_at, last_incident) "
            "VALUES (?,1,?,?)", (source, at, text))


if __name__ == "__main__":
    con = sqlite3.connect("listings.db")
    ensure(con)
    print("схема актуальна: метрики + очередь, journal=%s" %
          con.execute("PRAGMA journal_mode").fetchone()[0])
    con.close()
