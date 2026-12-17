# -*- coding: utf-8 -*-
"""F2: мультиисточники, дедуп-каскад и пересчёт вердикта.

Порядок слияния для новой записи:
  1. cadastralNumber (самый сильный ключ);
  2. нормализованный адрес + структурная совместимость
     (комнаты/площадь/цена), чтобы не склеить разные квартиры в одном доме;
  3. (source, source_id) — идемпотентность повторного сбора.

Телефон не является ключом слияния. При слиянии приоритет:
social > direct > calltracking; телефон соцпоста затирает коллтрекинг.

По умолчанию CLI работает в dry-run: копирует базу во временный файл,
прогоняет всё на копии и печатает отчёт. Запись в живую базу — только
с флагом --apply (после подтверждения владельца).

Запуск из корня репозитория:
    python sources/dedup.py --city Одинцово --sources cian,yandex,telegram,vk
    python sources/dedup.py --sources cian,yandex,telegram --telegram-fixture \\
        fixtures/telegram_real_posts.json --apply
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

# Корень репозитория — в sys.path до импортов проекта: иначе
# «python sources/dedup.py» из корня не находит db_schema (sys.path[0] — sources/).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db_schema
import owner_classifier
from contacts import canonical_url
from geo import normalize as normalize_city
from sources import cian, telegram, vk, yandex
from sources.base import RawListing, SourceBlocked, SourceError

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_CITY = "Одинцово"
SOURCE_PRIORITY = owner_classifier.SOURCE_PRIORITY
PHONE_PRIORITY = {"social": 3, "direct": 2, "calltracking": 1}
STREET_TOKENS = ("ул", "пр-т", "пр-д", "пер", "наб", "б-р", "ш", "мкр",
                 "пос", "дер", "с", "р-н")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def phone_key(value):
    """+7 (916) 123-45-67 -> 9161234567. Мусор -> None."""
    return owner_classifier.phone_key(value)


# --- Адрес -----------------------------------------------------------------

_ABBREVIATIONS = (
    (r"\bулица\b", "ул"),
    (r"\bул\.?\b", "ул"),
    (r"\bпроспект\b", "пр-т"),
    (r"\bпр-т\.?\b", "пр-т"),
    (r"\bпроезд\b", "пр-д"),
    (r"\bпр-д\.?\b", "пр-д"),
    (r"\bпереулок\b", "пер"),
    (r"\bпер\.?\b", "пер"),
    (r"\bнабережная\b", "наб"),
    (r"\bнаб\.?\b", "наб"),
    (r"\bбульвар\b", "б-р"),
    (r"\bб-р\.?\b", "б-р"),
    (r"\bшоссе\b", "ш"),
    (r"\bмикрорайон\b", "мкр"),
    (r"\bмкр\.?\b", "мкр"),
    (r"\bпоселок\b", "пос"),
    (r"\bпосёлок\b", "пос"),
    (r"\bпос\.?\b", "пос"),
    (r"\bдеревня\b", "дер"),
    (r"\bсело\b", "с"),
    (r"\bс\.?\b", "с"),
    (r"\bгород\b", "г"),
    (r"\bг\.?\b", "г"),
    (r"\bдом\b", "д"),
    (r"\bкорпус\b", "к"),
    (r"\bкорп\.?\b", "к"),
    (r"\bстроение\b", "стр"),
    (r"\bстр\.?\b", "стр"),
    (r"\bквартира\b", "кв"),
    (r"\bкв\.?\b", "кв"),
    (r"\bрайон\b", "р-н"),
    (r"\bр-н\.?\b", "р-н"),
)
_REGION_PHRASES = (
    "московская область", "московская обл", "московский регион",
    "одинцовский городской округ", "одинцовский г.о", "одинцовский г.о.",
    "одинцовский район", "одинцовский р-н", "одинцовский округ",
)
_STOP_TOKENS = {"г", "город", "обл", "область", "район", "р-н",
                "московская", "московский", "регион"}

# Номер квартиры в ключе адреса: normalize_address приводит «кв. 45» к «кв45».
_APARTMENT_RE = re.compile(r"(?:^|\s)кв(\d+\w*)")


def normalize_address(value, city=None):
    """Устойчивый ключ адреса: улица/дом/корпус/квартира без региона.

    Токены сортируются, чтобы «ул. Молодежная, 12» и «Молодежная улица, 12»
    дали один ключ. Пустой/неполный адрес -> None.
    """
    text = str(value or "").lower().replace("ё", "е")
    text = text.replace("&nbsp;", " ")
    for phrase in _REGION_PHRASES:
        text = text.replace(phrase, " ")
    if city:
        city_key = str(city).lower().replace("ё", "е")
        text = re.sub(r"\b%s\b" % re.escape(city_key), " ", text)
    for pattern, replacement in _ABBREVIATIONS:
        text = re.sub(pattern, replacement, text)
    text = re.sub(r"[^\w\s-]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\bд\s*(\d)", r"\1", text)
    text = re.sub(r"\b(\d)\s*к\s*(\d)", r"\1 к\2", text)
    text = re.sub(r"\bк\s*(\d)", r"к\1", text)
    text = re.sub(r"\bкв\s*(\d)", r"кв\1", text)
    tokens = [token for token in text.split()
              if token and token not in _STOP_TOKENS and token != "-"]
    if not tokens:
        return None
    return " ".join(sorted(tokens))


def address_key_usable(key):
    """Ключ годится для дедупа, только если в нём есть дом и улица/нас. пункт."""
    if not key:
        return False
    tokens = key.split()
    if len(tokens) < 2:
        return False
    if not any(token.isdigit() for token in tokens):
        return False
    return any(token in STREET_TOKENS for token in tokens) or len(tokens) >= 3


def apartment_of(addr_norm):
    """Номер квартиры из ключа адреса ('12 кв45 ленина ул' -> '45') или None."""
    match = _APARTMENT_RE.search(addr_norm or "")
    return match.group(1) if match else None


def same_apartment(first, second):
    """False — только когда номер квартиры известен у обоих адресов и разный:
    разные квартиры одного дома не склеиваются ни по одному ключу."""
    one, two = apartment_of(first), apartment_of(second)
    return one is None or two is None or one == two


def _compatible(existing, raw, addr_norm):
    """Адресный матч не должен склеивать разные квартиры одного дома."""
    if not same_apartment(existing.get("address_norm"), addr_norm):
        return False
    checks = 0
    old_rooms = existing.get("rooms")
    if old_rooms not in (None, "") and raw.rooms:
        if str(old_rooms).strip() != str(raw.rooms).strip():
            return False
        checks += 1
    old_area = existing.get("area")
    if old_area not in (None, "", 0) and raw.area:
        try:
            diff = abs(float(old_area) - float(raw.area))
            if diff / max(float(old_area), float(raw.area), 1.0) > 0.05:
                return False
            checks += 1
        except (TypeError, ValueError):
            pass
    old_price = existing.get("price")
    if old_price not in (None, "", 0) and raw.price:
        try:
            diff = abs(float(old_price) - float(raw.price))
            if diff / max(float(old_price), float(raw.price), 1.0) > 0.15:
                return False
            checks += 1
        except (TypeError, ValueError):
            pass
    if checks:
        return True
    # Без структурных полей адресный дедуп разрешён только при квартире.
    return bool(re.search(r"кв\d", addr_norm or ""))


# --- Сырые записи -----------------------------------------------------------

def upsert_raw(conn, raw, fetched_at=None):
    fetched_at = fetched_at or now_iso()
    addr_norm = normalize_address(raw.address, raw.city)
    conn.execute(
        "INSERT INTO raw_listings "
        "(source, source_id, city, address, price, rooms, area, phone, "
        " is_owner_hint, description, url, photos, published_at, raw_json, "
        " cadastral_number, address_norm, phone_norm, author_type, "
        " agent_risk, is_by_homeowner, is_calltracking_enabled, "
        " phone_is_calltracking, fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source, source_id) DO UPDATE SET "
        " city=excluded.city, address=excluded.address, price=excluded.price, "
        " rooms=excluded.rooms, area=excluded.area, phone=excluded.phone, "
        " is_owner_hint=excluded.is_owner_hint, "
        " description=excluded.description, url=excluded.url, "
        " photos=excluded.photos, published_at=excluded.published_at, "
        " raw_json=excluded.raw_json, cadastral_number=excluded.cadastral_number, "
        " address_norm=excluded.address_norm, phone_norm=excluded.phone_norm, "
        " author_type=excluded.author_type, agent_risk=excluded.agent_risk, "
        " is_by_homeowner=excluded.is_by_homeowner, "
        " is_calltracking_enabled=excluded.is_calltracking_enabled, "
        " phone_is_calltracking=excluded.phone_is_calltracking, "
        " fetched_at=excluded.fetched_at",
        (raw.source, raw.source_id, raw.city, raw.address, raw.price, raw.rooms,
         raw.area, raw.phone, raw.is_owner_hint, raw.description, raw.url,
         json.dumps(raw.photos, ensure_ascii=False),
         raw.published_at,
         json.dumps(raw.raw_json, ensure_ascii=False, default=str),
         raw.cadastral_number, addr_norm, phone_key(raw.phone),
         raw.author_type, raw.agent_risk, raw.is_by_homeowner,
         raw.is_calltracking_enabled, raw.phone_is_calltracking,
         fetched_at))
    return addr_norm


def backfill_address_norm(conn):
    """Заполнить address_norm у старых лотов, иначе они не участвуют в дедупе."""
    rows = conn.execute(
        "SELECT url, city, address FROM listings "
        "WHERE address IS NOT NULL AND address <> '' "
        "AND (address_norm IS NULL OR address_norm = '')").fetchall()
    updated = 0
    for row in rows:
        key = normalize_address(row["address"], row["city"])
        if key:
            conn.execute("UPDATE listings SET address_norm=? WHERE url=?",
                         (key, row["url"]))
            updated += 1
    if updated:
        conn.commit()
    return updated


# --- Поиск и слияние --------------------------------------------------------

def _source_match(conn, raw):
    row = conn.execute(
        "SELECT listing_id FROM listing_sources "
        "WHERE source=? AND source_id=?",
        (raw.source, raw.source_id)).fetchone()
    return row["listing_id"] if row else None


def _cadastral_match(conn, cadastral):
    if not cadastral:
        return None
    row = conn.execute(
        "SELECT url FROM listings WHERE cadastral_number=? LIMIT 1",
        (cadastral,)).fetchone()
    if row:
        return row["url"]
    row = conn.execute(
        "SELECT ls.listing_id FROM listing_sources ls "
        "JOIN raw_listings rl ON rl.source=ls.source "
        " AND rl.source_id=ls.source_id "
        "WHERE rl.cadastral_number=? LIMIT 1",
        (cadastral,)).fetchone()
    return row["listing_id"] if row else None


def _address_candidates(conn, addr_norm, city):
    params = [addr_norm]
    city_sql = ""
    if city:
        city_sql = " AND (city IS NULL OR lower(city)=lower(?))"
        params.append(city)
    rows = [dict(row) for row in conn.execute(
        "SELECT url AS listing_id, city, rooms, area, price, address_norm "
        "FROM listings WHERE address_norm=?" + city_sql, params)]
    params = [addr_norm]
    city_sql_l = ""
    if city:
        city_sql_l = " AND (l.city IS NULL OR lower(l.city)=lower(?))"
        params.append(city)
    rows.extend(dict(row) for row in conn.execute(
        "SELECT ls.listing_id, l.city, l.rooms, l.area, l.price "
        "FROM listing_sources ls "
        "JOIN raw_listings rl ON rl.source=ls.source "
        " AND rl.source_id=ls.source_id "
        "JOIN listings l ON l.url=ls.listing_id "
        "WHERE rl.address_norm=?" + city_sql_l, params))
    return rows


def apartments_known(conn, listing_id):
    """Номера квартир, которые уже известны о лоте: по адресу его строки и по
    адресам связанных с ним карточек (listing_sources)."""
    numbers = set()
    row = conn.execute("SELECT address_norm FROM listings WHERE url=?",
                       (listing_id,)).fetchone()
    if row and row[0]:
        numbers.add(apartment_of(row[0]))
    for row in conn.execute(
            "SELECT rl.address_norm FROM listing_sources ls "
            "JOIN raw_listings rl ON rl.source=ls.source "
            " AND rl.source_id=ls.source_id WHERE ls.listing_id=?",
            (listing_id,)):
        if row and row[0]:
            numbers.add(apartment_of(row[0]))
    numbers.discard(None)
    return numbers


def cadastral_keeps_apartment(conn, listing_id, addr_norm):
    """Кадастровый номер — самый сильный ключ, но у дома бывает один номер на
    все квартиры. False — у новой карточки известен номер квартиры, а лоту он
    известен как другой: склеивать нельзя."""
    mine = apartment_of(addr_norm)
    if not mine:
        return True
    known = apartments_known(conn, listing_id)
    return not known or mine in known


def find_match(conn, raw, addr_norm, refused=None):
    """(listing_id, reason) или (None, None). refused — список, куда попадает
    (лот, кадастровый номер), если кадастровый ключ отвергнут правилом
    «разные квартиры не склеивать»."""
    cadastral = _cadastral_match(conn, raw.cadastral_number)
    if (cadastral and not cadastral_keeps_apartment(
            conn, cadastral, addr_norm)):
        if refused is not None:
            refused.append((cadastral, raw.cadastral_number))
        cadastral = None
    address = None
    if addr_norm and address_key_usable(addr_norm):
        candidates = [item for item in
                      _address_candidates(conn, addr_norm, raw.city)
                      if _compatible(item, raw, addr_norm)]
        if candidates:
            candidates.sort(
                key=lambda item: (
                    str(item.get("rooms")) == str(raw.rooms),
                    item.get("area") == raw.area,
                    abs((item.get("price") or 0) - (raw.price or 0))),
                reverse=True)
            address = candidates[0]["listing_id"]

    source = _source_match(conn, raw)
    match = cadastral or address
    # Повторный source_id важнее случайного совпадения адреса: одна и та же
    # карточка не должна переезжать между лотами.
    if match and source and source != match:
        return source, "source"
    if match:
        return match, "cadastral" if match == cadastral else "address"
    if source:
        return source, "source"
    return None, None


def _phone_source_of(raw):
    if not raw.phone:
        return None
    if raw.source in ("telegram", "vk"):
        return "social"
    if raw.phone_is_calltracking == 1:
        return "calltracking"
    return "direct"


def choose_phone(listing, raw):
    current = listing.get("phone")
    current_source = listing.get("phone_source")
    if current and not current_source:
        current_source = ("calltracking"
                          if listing.get("phone_is_calltracking") == 1
                          else "direct")
    new_source = _phone_source_of(raw)
    if not raw.phone:
        return current, current_source, listing.get("phone_is_calltracking")
    if not current:
        calltracking = 0 if new_source == "social" else raw.phone_is_calltracking
        return raw.phone, new_source, calltracking
    if PHONE_PRIORITY.get(new_source, 0) >= PHONE_PRIORITY.get(current_source, 0):
        calltracking = (0 if new_source == "social"
                        else (raw.phone_is_calltracking
                              if raw.phone_is_calltracking is not None
                              else listing.get("phone_is_calltracking")))
        return raw.phone, new_source, calltracking
    return current, current_source, listing.get("phone_is_calltracking")


def _merge_values(listing, raw, addr_norm):
    structured = raw.source in ("cian", "yandex")
    existing_structured = (listing.get("source") or "") in ("cian", "yandex")

    def pick(field, value):
        current = listing.get(field)
        if value is None or value == "":
            return current
        if current is None or current == "":
            return value
        if structured and not existing_structured and field in (
                "price", "rooms", "area", "address"):
            return value
        return current

    address = pick("address", raw.address)
    address_norm = listing.get("address_norm")
    if address == raw.address and addr_norm:
        address_norm = addr_norm
    elif not address_norm and address:
        address_norm = normalize_address(address, listing.get("city"))

    phone, phone_source, phone_calltracking = choose_phone(listing, raw)
    homeowner_values = [listing.get("is_by_homeowner"), raw.is_by_homeowner]
    if 0 in homeowner_values:
        homeowner = 0
    elif 1 in homeowner_values:
        homeowner = 1
    else:
        homeowner = None
    calltracking_values = [listing.get("is_calltracking_enabled"),
                           raw.is_calltracking_enabled]
    if 1 in calltracking_values:
        calltracking_enabled = 1
    elif 0 in calltracking_values:
        calltracking_enabled = 0
    else:
        calltracking_enabled = None
    risks = [value for value in (listing.get("agent_risk"), raw.agent_risk)
             if value is not None]
    agent_risk = max(risks) if risks else None

    description = listing.get("description_short")
    if not description or not existing_structured:
        description = raw.description or description
    title = listing.get("title") or (raw.description or "")[:120] or address

    return {
        "title": title,
        "price": pick("price", raw.price),
        "rooms": pick("rooms", raw.rooms),
        "area": pick("area", raw.area),
        "author_type": listing.get("author_type") or raw.author_type,
        "is_owner": 1 if (listing.get("is_owner") == 1
                          or raw.is_owner_hint == 1) else 0,
        "agent_risk": agent_risk,
        "published_at": listing.get("published_at") or raw.published_at,
        "phone": phone,
        "phone_is_calltracking": phone_calltracking,
        "address": address,
        "address_norm": address_norm,
        "photo_url": listing.get("photo_url") or (raw.photos[0]
                                                   if raw.photos else None),
        "is_by_homeowner": homeowner,
        "is_calltracking_enabled": calltracking_enabled,
        "description_short": description,
        "cadastral_number": (listing.get("cadastral_number")
                             or raw.cadastral_number),
        "phone_source": phone_source,
        "last_seen": now_iso(),
    }


def _update_listing(conn, listing_id, values):
    fields = list(values)
    sql = "UPDATE listings SET %s WHERE url=?" % ", ".join(
        "%s=?" % field for field in fields)
    conn.execute(sql, [values[field] for field in fields] + [listing_id])


def merge_listing(conn, listing_id, raw, addr_norm):
    row = conn.execute("SELECT * FROM listings WHERE url=?",
                       (listing_id,)).fetchone()
    if not row:
        return False
    _update_listing(conn, listing_id,
                    _merge_values(dict(row), raw, addr_norm))
    return True


def _new_url(raw):
    # адрес любой карточки — в каноническом виде: иначе одна и та же
    # карточка ЦИАН ложится второй строкой (адаптеры брали fullUrl с
    # поддоменом города и параметром поиска)
    if raw.url:
        return canonical_url(raw.url)
    return "https://%s/%s" % (raw.source, quote(raw.source_id, safe=""))


def create_listing(conn, raw, addr_norm):
    """(listing_id, created). Если URL уже есть — сливаем в него."""
    url = _new_url(raw)
    existing = conn.execute("SELECT url FROM listings WHERE url=?",
                            (url,)).fetchone()
    if existing:
        merge_listing(conn, url, raw, addr_norm)
        return url, False
    city, region = normalize_city(raw.city)
    phone_source = _phone_source_of(raw)
    phone_calltracking = (0 if phone_source == "social"
                          else raw.phone_is_calltracking)
    now = now_iso()
    conn.execute(
        "INSERT INTO listings "
        "(url, city, region, title, price, rooms, area, author_type, is_owner, "
        " first_seen, last_seen, price_dropped, agent_risk, source, "
        " published_at, detected_at, phone, phone_is_calltracking, address, "
        " photo_url, is_by_homeowner, is_calltracking_enabled, "
        " description_short, verdict, verdict_rules, cadastral_number, "
        " address_norm, phone_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (url, city or raw.city, region,
         (raw.description or "")[:120] or raw.address or raw.source_id,
         raw.price, raw.rooms, raw.area, raw.author_type,
         1 if raw.is_owner_hint == 1 else 0, now, now, 0, raw.agent_risk,
         raw.source, raw.published_at, now, raw.phone, phone_calltracking,
         raw.address, raw.photos[0] if raw.photos else None,
         raw.is_by_homeowner, raw.is_calltracking_enabled, raw.description,
         None, None, raw.cadastral_number, addr_norm, phone_source))
    return url, True


def add_source(conn, listing_id, raw, seen_at=None):
    seen_at = seen_at or now_iso()
    conn.execute(
        "INSERT INTO listing_sources "
        "(listing_id, source, source_id, first_seen, last_seen) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(source, source_id) DO UPDATE SET "
        " last_seen=excluded.last_seen",
        (listing_id, raw.source, raw.source_id, seen_at, seen_at))


# --- Вердикт ----------------------------------------------------------------

def recalc_listing(conn, listing_id, rules, phone_counts, author_stats):
    """Пересчёт лота после слияния. Считает owner_classifier.listing_verdict —
    та же функция, что и полный прогон, чтобы пути не расходились."""
    return owner_classifier.listing_verdict(
        conn, listing_id, rules, phone_counts, author_stats)


# --- Здоровье источников ----------------------------------------------------

def record_health(conn, entry, attempted_at=None):
    attempted_at = attempted_at or now_iso()
    source = entry.get("source") or "unknown"
    status = entry.get("status") or "error"
    success = 1 if status in ("ok", "partial", "fixture") else 0
    failure = 1 if status in ("error", "blocked") else 0
    error = entry.get("error")
    notes = json.dumps({
        "count": entry.get("count", 0),
        "diagnostics": len(entry.get("diagnostics") or []),
    }, ensure_ascii=False)
    exists = conn.execute("SELECT source FROM source_health WHERE source=?",
                          (source,)).fetchone()
    if exists:
        conn.execute(
            "UPDATE source_health SET status=?, last_error=?, "
            " success_count=success_count+?, failure_count=failure_count+?, "
            " last_success_at=CASE WHEN ? THEN ? ELSE last_success_at END, "
            " last_attempt_at=?, notes=? WHERE source=?",
            (status, error, success, failure, success, attempted_at,
             attempted_at, notes, source))
    else:
        conn.execute(
            "INSERT INTO source_health "
            "(source, status, last_error, success_count, failure_count, "
            " last_success_at, last_attempt_at, notes) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (source, status, error, success, failure,
             attempted_at if success else None, attempted_at, notes))


def health_rows(conn):
    return [dict(row) for row in conn.execute(
        "SELECT source, status, last_error, success_count, failure_count, "
        "last_success_at, last_attempt_at, notes, incident_count, "
        "last_incident_at, last_incident FROM source_health "
        "ORDER BY source")]


# --- Прогон -----------------------------------------------------------------

def run(conn, raws, city=None, rules=None):
    conn.row_factory = sqlite3.Row
    db_schema.ensure(conn)
    rules = rules or owner_classifier.load_rules()
    phone_counts = owner_classifier.build_phone_counts(conn)
    author_stats = {}
    backfilled = backfill_address_norm(conn)

    stats = {
        "city": city,
        "fetched": Counter(),
        "new": Counter(),
        "dedup": Counter(),
        "updated": Counter(),
        "source_listings": defaultdict(set),
        "backfilled": backfilled,
        "verdicts": Counter({-1: 0, 1: 0, 2: 0}),
        "owners": Counter(),
        # журнал слияний: новые склейки и отказы «разные квартиры»
        "merged": Counter(),
        "refused_apartment": 0,
    }
    for raw in sorted(raws, key=lambda item: SOURCE_PRIORITY.get(
            item.source, 99)):
        addr_norm = upsert_raw(conn, raw)
        linked_before = _source_match(conn, raw)
        refused = []
        listing_id, reason = find_match(conn, raw, addr_norm, refused)
        # отказ пишем один раз — при первом сборе карточки
        for candidate, cadastral in (refused if linked_before is None else []):
            stats["refused_apartment"] += 1
            db_schema.record_merge(
                conn, candidate, "refused_apartment", source=raw.source,
                source_id=raw.source_id, merge_key=cadastral)
        if listing_id:
            merge_listing(conn, listing_id, raw, addr_norm)
            if reason == "source":
                stats["updated"][raw.source] += 1
            else:
                stats["dedup"][raw.source] += 1
            # повторный сбор той же карточки — не слияние: в журнале она уже есть
            if linked_before != listing_id and reason != "source":
                stats["merged"][reason] += 1
                db_schema.record_merge(
                    conn, listing_id, reason, source=raw.source,
                    source_id=raw.source_id,
                    merge_key=(raw.cadastral_number if reason == "cadastral"
                               else addr_norm))
        else:
            listing_id, created = create_listing(conn, raw, addr_norm)
            if created:
                stats["new"][raw.source] += 1
            else:
                stats["updated"][raw.source] += 1
                if linked_before != listing_id:
                    stats["merged"]["url"] += 1
                    db_schema.record_merge(
                        conn, listing_id, "url", source=raw.source,
                        source_id=raw.source_id, merge_key=listing_id)
        add_source(conn, listing_id, raw)
        recalc_listing(conn, listing_id, rules, phone_counts, author_stats)
        stats["source_listings"][raw.source].add(listing_id)
        stats["fetched"][raw.source] += 1

    touched = set()
    for listing_ids in stats["source_listings"].values():
        touched.update(listing_ids)
    for listing_id in touched:
        row = conn.execute("SELECT verdict FROM listings WHERE url=?",
                           (listing_id,)).fetchone()
        if not row:
            continue
        stats["verdicts"][row["verdict"]] += 1
        if row["verdict"] == 1:
            for source, listing_ids in stats["source_listings"].items():
                if listing_id in listing_ids:
                    stats["owners"][source] += 1
    conn.commit()
    return stats


# --- Сбор источников --------------------------------------------------------

def fetch_all(city, sources, telegram_fixture=None):
    """Собрать raws со всех источников, не падая на одном."""
    raws, health = [], []
    for name in sources:
        name = name.strip().lower()
        if not name:
            continue
        try:
            if name == "telegram" and telegram_fixture:
                found, diagnostics = telegram.load_fixture(
                    telegram_fixture, city=city)
                raws.extend(found)
                health.append({
                    "source": "telegram:fixture",
                    "status": "fixture",
                    "count": len(found),
                    "diagnostics": diagnostics,
                })
            elif name == "telegram":
                before = len(health)
                found = telegram.fetch(city, health=health)
                raws.extend(found)
                if len(health) == before:
                    health.append({"source": "telegram", "status": "error",
                                   "error": "нет каналов", "count": 0})
            elif name == "vk":
                before = len(health)
                found = vk.fetch(city, health=health)
                raws.extend(found)
                if len(health) == before:
                    health.append({"source": "vk", "status": "ok",
                                   "count": len(found)})
            elif name == "cian":
                found = cian.fetch(city)
                raws.extend(found)
                health.append({"source": "cian", "status": "ok",
                               "count": len(found)})
            elif name == "yandex":
                found = yandex.fetch(city)
                raws.extend(found)
                health.append({"source": "yandex", "status": "ok",
                               "count": len(found)})
            else:
                health.append({"source": name, "status": "error",
                               "error": "неизвестный источник", "count": 0})
        except SourceBlocked as error:
            health.append({"source": name, "status": "blocked",
                           "error": str(error), "count": 0})
        except SourceError as error:
            health.append({"source": name, "status": "error",
                           "error": str(error), "count": 0})
        except Exception as error:  # noqa: BLE001 - источник не валит прогон
            health.append({"source": name, "status": "error",
                           "error": "%s: %s" % (type(error).__name__, error),
                           "count": 0})
    return raws, health


def diagnostics_of(raws, health):
    items = []
    for raw in raws:
        for item in (raw.meta or {}).get("diagnostics") or []:
            items.append(dict(item))
    for entry in health:
        for item in entry.get("diagnostics") or []:
            items.append(dict(item))
    seen, unique = set(), []
    for item in items:
        key = (item.get("reason"), item.get("value"), item.get("snippet"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def execute(conn, city, sources, telegram_fixture=None):
    raws, health = fetch_all(city, sources, telegram_fixture)
    stats = run(conn, raws, city=city)
    for entry in health:
        record_health(conn, entry)
    conn.commit()
    return stats, health, diagnostics_of(raws, health)


def dry_run(db_path, city, sources, telegram_fixture=None):
    source = sqlite3.connect(db_path)
    handle = tempfile.NamedTemporaryFile(prefix="f2_dry_", suffix=".db",
                                         delete=False)
    handle.close()
    target = sqlite3.connect(handle.name)
    try:
        source.backup(target)
    finally:
        source.close()
    try:
        stats, _health, diagnostics = execute(
            target, city, sources, telegram_fixture)
        return stats, health_rows(target), diagnostics
    finally:
        target.close()
        try:
            os.unlink(handle.name)
        except OSError:
            pass


# --- Отчёт ------------------------------------------------------------------

def print_report(stats, health, diagnostics, mode, db_path, city):
    print("[%s] F2 мультиисточники, город=%s, база=%s" % (
        mode, city or "все", db_path))
    print("источник          получено  новых  дедуп  обновлено  собственников")
    sources = sorted(set(stats["fetched"]) | set(stats["new"])
                     | set(stats["dedup"]) | set(stats["updated"])
                     | {row["source"] for row in health
                        if row["source"] in ("cian", "yandex",
                                             "telegram", "vk")})
    for source in sources:
        print("  %-15s %8d %6d %6d %10d %13d" % (
            source, stats["fetched"][source], stats["new"][source],
            stats["dedup"][source], stats["updated"][source],
            stats["owners"][source]))
    print("вердикты затронутых лотов: 1 (собственник)=%d, 2 (агент)=%d, "
          "-1 (не знаем)=%d" % (
              stats["verdicts"][1], stats["verdicts"][2],
              stats["verdicts"][-1]))
    if stats.get("backfilled"):
        print("address_norm заполнен у старых лотов: %d" %
              stats["backfilled"])
    if stats.get("merged") or stats.get("refused_apartment"):
        print("журнал слияний cluster_merges: склеек %s; отказов «разные "
              "квартиры одного дома»: %d" % (
                  ", ".join("%s %d" % item for item in sorted(stats["merged"].items()))
                  or "нет", stats["refused_apartment"]))

    print("source_health:")
    if not health:
        print("  —")
    for row in health:
        print("  %-28s %-8s ok=%d fail=%d %s" % (
            row["source"], row["status"] or "—", row["success_count"],
            row["failure_count"], row.get("last_error") or ""))
    incidents = [row for row in health if row.get("incident_count")]
    if incidents:
        print("инциденты (лот-агент дошёл до выдачи, помечен после звонка):")
        for row in incidents:
            print("  %-28s %3d  последний %s  %s" % (
                row["source"], row["incident_count"],
                row["last_incident_at"], row["last_incident"]))

    print("топ-10 диагностик Telegram-регэкспов (кандидаты в ложные):")
    if not diagnostics:
        print("  —")
    counts = Counter(item.get("reason") or "unknown" for item in diagnostics)
    for reason, number in counts.most_common(10):
        example = next(item for item in diagnostics
                       if (item.get("reason") or "unknown") == reason)
        snippet = " ".join(str(example.get("snippet") or "").split())[:160]
        print("  %-28s %3d  пример: %s" % (reason, number, snippet))
    print("режим: %s" % ("ЗАПИСЬ В БАЗУ" if mode.startswith("APPLY")
                        else "DRY-RUN (живая база не изменялась)"))


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="F2: мультиисточники, дедуп, пересчёт вердикта")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--city", default=DEFAULT_CITY)
    parser.add_argument("--sources", default="cian,yandex,telegram,vk",
                        help="через запятую: cian,yandex,telegram,vk")
    parser.add_argument("--telegram-fixture", default=None,
                        help="JSON с реальными постами для офлайн-прогона")
    parser.add_argument("--apply", action="store_true",
                        help="писать в живую базу (по умолчанию dry-run)")
    args = parser.parse_args(argv)
    sources = [item for item in args.sources.split(",") if item.strip()]
    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1
    if args.apply:
        conn = sqlite3.connect(args.db)
        try:
            stats, health, diagnostics = execute(
                conn, args.city, sources, args.telegram_fixture)
            health = health_rows(conn)
        finally:
            conn.close()
        print_report(stats, health, diagnostics, "APPLY", args.db, args.city)
    else:
        stats, health, diagnostics = dry_run(
            args.db, args.city, sources, args.telegram_fixture)
        print_report(stats, health, diagnostics, "DRY-RUN", args.db, args.city)
    return 0


if __name__ == "__main__":
    sys.exit(main())
