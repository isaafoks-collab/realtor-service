# -*- coding: utf-8 -*-
"""Скоринг лота — первая версия (24.12.2026, блок 5.1).

Задача мастера: «в ленте — не всё подряд, а лучшее». Базовые критерии
предложены мастером 24.12: свежесть объявления, цена ниже медианы по
району, наличие оффера. Веса и пороги — рабочие, до правки по опыту
Людмилы (она оценивает лоты сама; балл только ускоряет просмотр).

Состав (максимум 100):
- свежесть — 40: сколько часов прошло с публикации;
- цена — 40: цена за м² лота к медиане по тому же городу и комнатности
  (все лоты базы за MEDIAN_WINDOW_DAYS суток). Границ районов в данных
  нет, поэтому медиана по городу, а не по району;
- оффер — 20: сколько данных лота заполнено (адрес, площадь, этаж,
  описание, телефон).

Штраф: телефон общий с другими лотами (агентский след) — минус 30.
Медиана считается одним запросом по индексу published_at и держится
в памяти CACHE_SEC секунд: лента /live спрашивает её при каждом обновлении.
"""
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

MAX_POINTS = 100
MEDIAN_WINDOW_DAYS = 30
CACHE_SEC = 600
# меньше такой площади цена за м² не считается — в базе есть опечатки
MIN_AREA_M2 = 10.0
# меньше столько лотов в группе — медиана по одной комнатности ненадёжна,
# берётся общая по городу
MEDIAN_MIN_LOTS = 5

FRESH_STEPS = ((2, 40), (6, 34), (12, 28), (24, 18), (72, 6))
# отклонение от медианы, % (верхняя граница) -> баллы
PRICE_STEPS = ((-15, 40), (-7, 34), (0, 28), (7, 18), (15, 8))
OFFER_POINTS = (("address", 6), ("total_area", 4), ("floor_number", 3),
                ("description_short", 4), ("phone", 3))
SHARED_PHONE_PENALTY = 30
SHARED_PHONE_MIN = 3


def _now(now=None):
    return datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)


def parse_iso(value):
    """ISO-строка базы -> datetime UTC; нет или мусор -> None."""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def step_points(steps, value):
    """Баллы по ступеням: value <= верхней границы первой подходящей."""
    for edge, points in steps:
        if value <= edge:
            return points
    return 0


def freshness_points(age_hours):
    if age_hours is None:
        return 0
    return step_points(FRESH_STEPS, max(0.0, age_hours))


def price_points(deviation_pct):
    """deviation_pct — на сколько процентов ₽/м² лота выше медианы."""
    if deviation_pct is None:
        return 0
    return step_points(PRICE_STEPS, deviation_pct)


def offer_points(lot):
    filled = 0
    for field, weight in OFFER_POINTS:
        value = lot.get(field)
        if value in (None, ""):
            continue
        if field == "floor_number" and value == 0:
            continue
        if field == "total_area" and not float(value) >= MIN_AREA_M2:
            continue
        filled += weight
    return filled


def price_m2(lot):
    """Цена за м² лота или None (нет цены, площади или площадь — опечатка)."""
    price, area = lot.get("price"), lot.get("total_area")
    try:
        price, area = float(price), float(area)
    except (TypeError, ValueError):
        return None
    if price <= 0 or area < MIN_AREA_M2:
        return None
    return price / area


def score_lot(lot, median=None, shared=0, now=None):
    """Балл лота 0..100 и расшифровка по критериям."""
    published = parse_iso(lot.get("published_at") or lot.get("detected_at"))
    age_hours = None
    if published is not None:
        age_hours = max(0.0, (_now(now) - published).total_seconds() / 3600.0)
    per_m2 = price_m2(lot)
    deviation = None
    if per_m2 is not None and median:
        deviation = (per_m2 / median - 1.0) * 100.0
    penalty = SHARED_PHONE_PENALTY if shared >= SHARED_PHONE_MIN else 0
    fresh = freshness_points(age_hours)
    priced = price_points(deviation)
    offer = offer_points(lot)
    points = max(0, min(MAX_POINTS, fresh + priced + offer - penalty))
    return {
        "points": points,
        "freshness": fresh,
        "price": priced,
        "offer": offer,
        "penalty": penalty,
        "age_hours": None if age_hours is None else round(age_hours, 1),
        "price_m2": None if per_m2 is None else round(per_m2),
        "median_m2": round(median) if median else None,
        "deviation_pct": None if deviation is None else round(deviation, 1),
        "label": score_label(points),
    }


def score_label(points):
    if points >= 75:
        return "горячий"
    if points >= 50:
        return "стоит смотреть"
    return "обычный"


# --- Медианы ----------------------------------------------------------------

_CACHE = {}
_LOCK = threading.Lock()


def medians(db_path, city, now=None, cache=True):
    """{rooms: медиана ₽/м²} по городу за MEDIAN_WINDOW_DAYS суток и ключ
    None — медиана по всем комнатностям. None, если данных нет."""
    cache_key = (str(db_path), city)
    moment = time.time()
    with _LOCK:
        hit = _CACHE.get(cache_key)
        if cache and hit and moment - hit["at"] < CACHE_SEC:
            return hit["value"]
    since = (_now(now) - timedelta(days=MEDIAN_WINDOW_DAYS)).isoformat()
    by_rooms = {}
    every = []
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            rows = conn.execute(
                "SELECT rooms, price / COALESCE(total_area, area) FROM listings "
                "INDEXED BY idx_listings_published_at "
                "WHERE published_at >= ? AND city = ? AND price IS NOT NULL "
                "AND COALESCE(total_area, area) >= ?",
                (since, city, MIN_AREA_M2)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    for rooms, per_m2 in rows:
        if per_m2 is None or per_m2 <= 0:
            continue
        key = None if rooms in (None, "") else str(rooms)
        by_rooms.setdefault(key, []).append(per_m2)
        every.append(per_m2)
    result = {}
    if len(every) >= MEDIAN_MIN_LOTS:
        result[None] = statistics.median(every)
    for rooms, values in by_rooms.items():
        if len(values) >= MEDIAN_MIN_LOTS:
            result[rooms] = statistics.median(values)
    with _LOCK:
        _CACHE[cache_key] = {"at": moment, "value": result or None}
    return result or None


def median_for(table, rooms):
    """Медиана для комнатности лота; своей нет — общая по городу."""
    if not table:
        return None
    key = str(rooms) if rooms not in (None, "") else None
    return table.get(key) or table.get(None)


def reset_cache():
    with _LOCK:
        _CACHE.clear()
