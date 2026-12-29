# -*- coding: utf-8 -*-
"""Поиск по базе лотов: GET /api/search + страница с карточками.

Запуск:
    python webapp.py --db listings.db --port 8000
    python webapp.py --db data/listings_backup_20261130.sqlite --port 8000

API:
    GET /api/search?city=<город>&rooms=<n|studio>&sort=price_asc|price_desc&limit=10..50
        &fresh=<часы|all> — окно свежести; без параметра — вся база
    GET /api/status — состояние конвейера и последнего прогона (открыто, числа)
    GET /status — журнал прогонов парсера, тревоги, сводка (по коду доступа)
    GET /live — лента новых собственников: новые, архив, вторая волна;
        обновление долгим опросом /api/live (по коду доступа)
    POST /api/object-check {url, flat} — публичная карточка Росреестра для
        лота из ленты: кадастровый номер, площадь, стоимость, флаг расхождения
        площади с объявлением (по коду доступа; rosreestr.py)
Страница / по умолчанию показывает собственников за последние 48 часов
(выбор «Свежесть»: 48 часов · 7 суток · 30 суток · всё время).

Правило: чего нет в базе — прочерк «—» на странице. Динамика цены
считается только по реальным точкам price_history; из одной точки
динамика не выдумывается.
"""
import argparse
import html
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import alerts
import daily_digest
import db_schema
import livefeed
import rosreestr
import runlog
import watchdog_db
from owner_classifier import OWNER_SQL

DEFAULT_DB = os.environ.get("LISTINGS_DB", os.path.join(ROOT, "listings.db"))
DASH = "—"
# С 17.12.2026 страница по умолчанию показывает собственников, обнаруженных
# за последние DEFAULT_FRESH_H часов (аудит 16.12: из 2324 собственников
# свежих за 48 часов — 38, остальные — недельной и месячной давности).
# «За всё время» — выбором в форме или параметром fresh=all. /api/search без
# параметра fresh работает как раньше, без окна.
DEFAULT_FRESH_H = 48
MAX_FRESH_H = 24 * 365
FRESH_OPTIONS = ((48, "за 48 часов"), (24 * 7, "за 7 суток"),
                 (24 * 30, "за 30 суток"), (0, "за всё время"))
MSK = timezone(timedelta(hours=3))

SELECT_FIELDS = """
    url, city, price, rooms,
    COALESCE(total_area, area) AS total_area,
    living_area, kitchen_area,
    COALESCE(floor_number, floor) AS floor_number,
    COALESCE(floors_count, floors_total) AS floors_count,
    build_year, building_material, balconies_count, loggias_count,
    ceiling_height, is_by_homeowner, is_calltracking_enabled,
    address, phone, photo_url, published_at, description_short,
    condition_notes, newbuilding_status, deal_flags
"""


# --- Форматирование ---------------------------------------------------------

def fmt_num(value):
    if value is None:
        return DASH
    number = float(value)
    text = ("%.2f" % number).rstrip("0").rstrip(".")
    return text


def fmt_price(value):
    if value is None:
        return DASH
    return "{:,.0f}".format(float(value)).replace(",", " ") + " ₽"


def fmt_date(value):
    if not value:
        return DASH
    text = str(value)
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return "%s.%s.%s" % (match.group(3), match.group(2), match.group(1))
    return text


def fmt_area(value):
    return fmt_num(value) + " м²" if value is not None else DASH


def rooms_label(rooms, flags):
    if rooms not in (None, ""):
        return "%s-комн." % rooms
    if "студия" in (flags or ""):
        return "студия"
    return DASH


def seller_label(is_owner):
    if is_owner == 1:
        return "собственник"
    if is_owner == 0:
        return "агент или агентство"
    return DASH


def balcony_label(balconies, loggias):
    parts = []
    if balconies is not None:
        parts.append("балкон: %s" % balconies)
    if loggias is not None:
        parts.append("лоджия: %s" % loggias)
    return ", ".join(parts) if parts else DASH


# --- Поиск ------------------------------------------------------------------

def fresh_cutoff(hours, now=None):
    """Граница окна свежести (ISO UTC): старше неё лот в выдачу не попадает."""
    moment = datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)
    return (moment - timedelta(hours=hours)).isoformat()


def fresh_hours_of(value):
    """Параметр fresh страницы: часы (число), «all» — без окна; пусто и
    мусор — окно по умолчанию."""
    if value in (None, ""):
        return DEFAULT_FRESH_H
    if value == "all":
        return 0
    if str(value).isdigit() and 1 <= int(value) <= MAX_FRESH_H:
        return int(value)
    return DEFAULT_FRESH_H


def _filters(city, rooms, also_urls=None, fresh_hours=None, now=None):
    # В поиск попадают только подтверждённые собственники (verdict=1).
    # Агенты (2) и «не знаем» (-1) остаются в базе, но не в выдаче. Исключение
    # — только для Mini App: «не знаем» с заявкой собственника на связи
    # (also_urls) показываются вместе с остальными (решение мастера 02.12.2026).
    where = ["price IS NOT NULL", OWNER_SQL]
    params = []
    if also_urls:
        where[1] = "(%s OR url IN (%s))" % (
            OWNER_SQL, ",".join("?" * len(also_urls)))
        params += list(also_urls)
    if city:
        where.append("city = ?")
        params.append(city)
    if rooms == "studio":
        where.append("(rooms IS NULL OR rooms = '') "
                     "AND (deal_flags LIKE '%студия%' "
                     "OR description_short LIKE '%студи%')")
    elif rooms:
        where.append("rooms = ?")
        params.append(str(rooms))
    if fresh_hours:
        # окно свежести: обнаружен не раньше границы; даты в базе — ISO UTC
        where.append("detected_at >= ?")
        params.append(fresh_cutoff(fresh_hours, now))
    return " AND ".join(where), params


def price_change(points):
    """Изменение от первой точки к последней. Меньше двух точек -> None."""
    if len(points) < 2:
        return None
    first, last = points[0]["price"], points[-1]["price"]
    delta = last - first
    percent = (delta / first * 100.0) if first else None
    direction = "up" if delta > 0 else "down" if delta < 0 else "flat"
    return {
        "from": first,
        "to": last,
        "delta": delta,
        "percent": percent,
        "direction": direction,
        "from_at": points[0]["captured_at"],
        "to_at": points[-1]["captured_at"],
    }


def search(db_path, city=None, rooms=None, sort="price_asc", limit=20,
           only_urls=None, first_urls=None, also_urls=None, fresh_hours=None,
           now=None):
    """only_urls — отдавать только эти лоты (пустой список — ничего);
    first_urls — эти лоты первыми при любой сортировке; also_urls — показать
    и эти лоты «не знаем». Всё это нужно только Mini App (контакт
    собственника); открытые / и /api/search параметров не задают.
    fresh_hours — окно свежести: только лоты, обнаруженные не раньше
    fresh_cutoff(fresh_hours); None — без окна (Mini App так и работает)."""
    limit = max(1, min(50, int(limit or 20)))
    order = "price IS NULL, price DESC" if sort == "price_desc" \
        else "price IS NULL, price ASC"
    where, params = _filters(city, rooms, also_urls, fresh_hours, now)
    if only_urls is not None:
        if not only_urls:
            return {"total": 0, "count": 0, "limit": limit, "city": city,
                    "rooms": rooms, "sort": sort, "items": [],
                    "fresh_hours": fresh_hours or None}
        where += " AND url IN (%s)" % ",".join("?" * len(only_urls))
        params = params + list(only_urls)
    order_params = []
    if first_urls:
        # NOT IN = 0 у лотов из списка — они и идут первыми
        order = "url NOT IN (%s), " % ",".join("?" * len(first_urls)) + order
        order_params = list(first_urls)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM listings WHERE " + where, params).fetchone()[0]
        rows = conn.execute(
            "SELECT " + SELECT_FIELDS + " FROM listings WHERE " + where +
            " ORDER BY " + order + " LIMIT ?",
            params + order_params + [limit]).fetchall()

        history = {}
        urls = [row["url"] for row in rows]
        if urls:
            marks = ",".join("?" * len(urls))
            for point in conn.execute(
                    "SELECT listing_id, price, captured_at FROM price_history "
                    "WHERE listing_id IN (" + marks + ") "
                    "ORDER BY captured_at ASC", urls):
                history.setdefault(point["listing_id"], []).append(
                    {"price": point["price"], "captured_at": point["captured_at"]})
    finally:
        conn.close()

    items = []
    for row in rows:
        points = history.get(row["url"], [])
        flags = [f.strip() for f in (row["deal_flags"] or "").split(";") if f.strip()]
        items.append({
            "url": row["url"],
            "city": row["city"],
            "price": row["price"],
            "rooms": row["rooms"],
            "rooms_label": rooms_label(row["rooms"], row["deal_flags"]),
            "total_area": row["total_area"],
            "living_area": row["living_area"],
            "kitchen_area": row["kitchen_area"],
            "floor_number": row["floor_number"],
            "floors_count": row["floors_count"],
            "build_year": row["build_year"],
            "building_material": row["building_material"],
            "balconies_count": row["balconies_count"],
            "loggias_count": row["loggias_count"],
            "ceiling_height": row["ceiling_height"],
            "is_by_homeowner": row["is_by_homeowner"],
            "is_calltracking_enabled": row["is_calltracking_enabled"],
            "seller_label": seller_label(row["is_by_homeowner"]),
            "address": row["address"],
            "phone": row["phone"],
            "photo_url": row["photo_url"],
            "published_at": row["published_at"] or (
                points[0]["captured_at"] if points else None),
            "description_short": row["description_short"],
            "condition_notes": row["condition_notes"],
            "newbuilding_status": row["newbuilding_status"],
            "deal_flags": flags,
            "has_deal_flags": bool(flags),
            "price_history": points,
            "price_change": price_change(points),
        })
    return {"total": total, "count": len(items), "limit": limit,
            "city": city, "rooms": rooms, "sort": sort, "items": items,
            "fresh_hours": fresh_hours or None}


def cities(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT city FROM listings WHERE city IS NOT NULL "
            "AND city <> '' ORDER BY city")]
    finally:
        conn.close()


def room_options(db_path):
    conn = sqlite3.connect(db_path)
    try:
        values = [r[0] for r in conn.execute(
            "SELECT DISTINCT rooms FROM listings WHERE rooms IS NOT NULL "
            "AND rooms <> '' ORDER BY CAST(rooms AS INTEGER)")]
    finally:
        conn.close()
    return values


def _backup_copies(db_path):
    """[(время, имя)] копий базы в backups/ рядом с базой — их кладёт туда
    утренний прогон."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    try:
        return [(os.path.getmtime(os.path.join(folder, name)), name)
                for name in os.listdir(folder)
                if name.startswith("listings_backup_")]
    except OSError:
        return []


def backup_age_hours(db_path):
    """Сколько часов назад сделана свежая копия базы — утренний прогон кладёт
    её в backups/ рядом с базой. None — копий нет. Наружная проверка (site-check)
    так видит, что утренний прогон перестал делать копии: оповещения с сервера
    не уходят (Telegram не используется с 09.12.2026), тревога пишется в ленту
    сайта (alerts.py)."""
    copies = _backup_copies(db_path)
    if not copies:
        return None
    return round((time.time() - max(stamp for stamp, _ in copies)) / 3600.0, 2)


def latest_backup(db_path):
    """Имя свежей копии базы или None."""
    copies = _backup_copies(db_path)
    return max(copies)[1] if copies else None


# --- Страница ---------------------------------------------------------------

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Поиск лотов — realtor-service</title>
<style>
  :root {{
    --bg:#ffffff; --text:#1a1a1a; --muted:#5b6470; --card:#f7f8fa;
    --border:#dfe3e8; --accent:#0b57d0; --up:#b42318; --down:#067647;
    --badge:#eef4ff; --badge-text:#0b57d0; --warn:#fff4e5; --warn-text:#8a4b00;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg:#121212; --text:#e6e6e6; --muted:#9aa4b2; --card:#1c1f24;
      --border:#2c3138; --accent:#7fb0ff; --up:#ff8a80; --down:#69db7c;
      --badge:#1a2a44; --badge-text:#a9c7ff; --warn:#3a2a10; --warn-text:#ffc078;
    }}
  }}
  body {{
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    max-width: 980px; margin: 0 auto; padding: 1rem; background: var(--bg);
    color: var(--text); font-size: 16px; line-height: 1.45;
  }}
  h1 {{ font-size: 1.5rem; margin: .5rem 0 1rem; }}
  form {{ display: flex; flex-wrap: wrap; gap: .6rem; margin-bottom: 1.2rem; }}
  label {{ display: flex; flex-direction: column; font-size: .85rem; color: var(--muted); }}
  select, button {{ font-size: 1rem; padding: .45rem .6rem; border-radius: 8px;
    border: 1px solid var(--border); background: var(--bg); color: var(--text); }}
  button {{ background: var(--accent); color: #fff; border-color: var(--accent);
    cursor: pointer; font-weight: 600; }}
  .summary {{ color: var(--muted); margin-bottom: 1rem; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: .9rem 1rem; margin-bottom: 1rem; }}
  .row {{ margin: .25rem 0; }}
  .row1 {{ display: flex; flex-wrap: wrap; gap: .7rem; align-items: baseline; }}
  .price {{ font-size: 1.35rem; font-weight: 700; color: var(--accent); }}
  .rooms {{ font-weight: 600; }}
  .muted {{ color: var(--muted); }}
  .badge {{ display: inline-block; padding: .1rem .5rem; border-radius: 999px;
    background: var(--badge); color: var(--badge-text); font-size: .8rem;
    font-weight: 600; margin-right: .3rem; }}
  .badge.warn {{ background: var(--warn); color: var(--warn-text); }}
  .card img {{ width: 100%; max-height: 220px; object-fit: cover; border-radius: 8px;
    margin: .5rem 0; }}
  .nophoto {{ display: flex; align-items: center; justify-content: center;
    height: 120px; border: 1px dashed var(--border); border-radius: 8px;
    color: var(--muted); margin: .5rem 0; }}
  .desc {{ margin: .35rem 0 0; display: -webkit-box; -webkit-line-clamp: 3;
    -webkit-box-orient: vertical; overflow: hidden; }}
  .dynamics {{ margin-top: .5rem; font-weight: 600; }}
  .dynamics.up {{ color: var(--up); }}
  .dynamics.down {{ color: var(--down); }}
  .dynamics.neutral {{ color: var(--muted); font-weight: 400; }}
  .indicator {{ font-size: .9rem; color: var(--muted); margin: -.7rem 0 1rem; }}
  .indicator.warn {{ color: var(--warn-text); font-weight: 600; }}
  .card.empty p {{ margin: .35rem 0; }}
  a {{ color: var(--accent); }}
</style>
</head>
<body>
<h1>Поиск лотов</h1>
{indicator}
<form method="get" action="/">
  <label>Город
    <select name="city">
      {city_options}
    </select>
  </label>
  <label>Комнатность
    <select name="rooms">
      <option value="">Любая</option>
      <option value="studio"{studio_selected}>Студия</option>
      {room_options}
    </select>
  </label>
  <label>Свежесть
    <select name="fresh">
      {fresh_options}
    </select>
  </label>
  <label>Сортировка по цене
    <select name="sort">
      <option value="price_asc"{asc_selected}>по возрастанию</option>
      <option value="price_desc"{desc_selected}>по убыванию</option>
    </select>
  </label>
  <label>На странице
    <select name="limit">
      {limit_options}
    </select>
  </label>
  <label>&nbsp;<button type="submit">Найти</button></label>
</form>
<div class="summary">{summary}</div>
{cards}
</body>
</html>
"""

CARD = """
<article class="card">
  <div class="row row1">
    <span class="price">{price}</span>
    <span class="rooms">{rooms}</span>
    <span class="muted">общая {total_area} / жилая {living_area} / кухня {kitchen_area}</span>
  </div>
  <div class="row muted">Этаж {floor} из {floors} | год постройки: {year} | материал: {material} | {balcony}</div>
  <div class="row">Продавец: <b>{seller}</b>{calltracking}{badges}</div>
  <div class="row">Адрес: {address} | Телефон: {phone} | <a href="{url}" target="_blank" rel="noopener">объявление</a></div>
  {photo}
  <div class="row muted">Опубликовано: {published}{condition}{newbuilding}</div>
  <p class="desc">{description}</p>
  <div class="dynamics {dynamics_class}">{dynamics}</div>
</article>
"""


def _options(values, selected, empty_label=None):
    out = []
    if empty_label:
        out.append('<option value="">%s</option>' % empty_label)
    for value in values:
        mark = " selected" if str(value) == str(selected) else ""
        out.append('<option value="%s"%s>%s</option>' %
                   (html.escape(str(value)), mark, html.escape(str(value))))
    return "\n      ".join(out)


def _fresh_options(selected):
    out = []
    for hours, label in FRESH_OPTIONS:
        value = str(hours) if hours else "all"
        mark = " selected" if hours == selected else ""
        out.append('<option value="%s"%s>%s</option>' % (value, mark, label))
    return "\n      ".join(out)


def _span(hours):
    return {24: "сутки", 168: "7 суток", 336: "14 суток",
            720: "30 суток"}.get(hours, "%d часов" % hours)


def _msk(iso):
    try:
        moment = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(MSK).strftime("%d.%m %H:%M") + " МСК"


def _ago(iso, now=None):
    """«только что» / «3 ч назад» / «5 суток назад»; пусто — даты нет."""
    try:
        moment = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    current = datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)
    hours = max(0.0, (current - moment.astimezone(timezone.utc)
                      ).total_seconds() / 3600.0)
    if hours < 1:
        return "только что"
    if hours < 48:
        return "%d ч назад" % round(hours)
    return "%d суток назад" % round(hours / 24)


def newest_detected(db_path, city=None, rooms=None):
    """Когда обнаружен самый новый собственник (ISO): без окна свежести,
    с теми же городом и комнатностью. None — таких лотов нет."""
    where, params = _filters(city, rooms)
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT MAX(detected_at) FROM listings WHERE " + where,
            params).fetchone()[0]
    finally:
        conn.close()


def _wider_links(city, rooms, sort, limit, fresh):
    """Ссылки на более широкие окна свежести (или всё время) с теми же
    фильтрами."""
    query = {}
    for key, value in (("city", city), ("rooms", rooms), ("sort", sort),
                       ("limit", limit)):
        if value not in (None, ""):
            query[key] = value
    out = []
    for hours, label in FRESH_OPTIONS:
        if hours and hours <= fresh:
            continue
        query["fresh"] = hours if hours else "all"
        out.append('<a href="/?%s">%s</a>' % (urlencode(query), label))
    return " · ".join(out)


def empty_state(db_path, city, rooms, sort, limit, fresh, now=None):
    """Заглушка пустой выдачи — связана с фильтром свежести (17.12.2026):
    за какой срок пусто, когда обнаружен последний собственник и как
    расширить окно. Без окна (за всё время) — как раньше."""
    if not fresh:
        return "<p class=\"muted\">Ничего не найдено. Измените фильтры.</p>"
    title = "За последние %s новых собственников%s нет." % (
        _span(fresh), " в городе %s" % city if city else "")
    try:
        last = newest_detected(db_path, city, rooms)
    except Exception:  # noqa: BLE001 - заглушка и с занятой базой откроется
        last = None
    if last:
        tail = "Последний собственник обнаружен: %s (%s)." % (
            _msk(last), _ago(last, now))
    else:
        tail = "По этим условиям в базе нет ни одного собственника."
    return ('<div class="card empty"><p><b>%s</b></p><p class="muted">%s</p>'
            '<p>Показать: %s</p></div>'
            % (html.escape(title), html.escape(tail),
               _wider_links(city, rooms, sort, limit, fresh)))


def render_page(db_path, params):
    city = params.get("city") or None
    rooms = params.get("rooms") or None
    sort = params.get("sort") or "price_asc"
    limit = params.get("limit") or 20
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    limit = max(10, min(50, limit))
    fresh = fresh_hours_of(params.get("fresh"))

    result = search(db_path, city=city, rooms=rooms, sort=sort, limit=limit,
                    fresh_hours=fresh)
    cards = []
    for item in result["items"]:
        change = item["price_change"]
        if change is None:
            if len(item["price_history"]) == 1:
                dynamics = "динамика появится после следующих прогонов парсера"
            else:
                dynamics = DASH
            dyn_class = "neutral"
        else:
            sign = "+" if change["delta"] > 0 else ""
            percent = ("" if change["percent"] is None
                       else " (%s%.1f%%)" % (sign, change["percent"]))
            arrow = "↑" if change["direction"] == "up" else \
                "↓" if change["direction"] == "down" else "→"
            dynamics = "%s %s%s ₽%s" % (
                arrow, sign, "{:,.0f}".format(change["delta"]).replace(",", " "),
                percent)
            dyn_class = change["direction"]

        badges = "".join('<span class="badge warn">%s</span>' % html.escape(flag)
                         for flag in item["deal_flags"])
        calltracking = ""
        if item["is_calltracking_enabled"] == 1:
            calltracking = '<span class="badge">звонок через ЦИАН</span>'
        condition = ""
        if item["condition_notes"]:
            condition = " | состояние квартиры: %s" % html.escape(item["condition_notes"])
        newbuilding = ""
        if item["newbuilding_status"]:
            newbuilding = " | дом: %s" % html.escape(item["newbuilding_status"])

        photo = ('<img src="%s" alt="фото лота" loading="lazy">' %
                 html.escape(item["photo_url"])) if item["photo_url"] else \
                '<div class="nophoto">фото нет</div>'
        phone = html.escape(item["phone"]) if item["phone"] else DASH

        cards.append(CARD.format(
            price=fmt_price(item["price"]),
            rooms=html.escape(item["rooms_label"]),
            total_area=fmt_area(item["total_area"]),
            living_area=fmt_area(item["living_area"]),
            kitchen_area=fmt_area(item["kitchen_area"]),
            floor=item["floor_number"] if item["floor_number"] is not None else DASH,
            floors=item["floors_count"] if item["floors_count"] is not None else DASH,
            year=item["build_year"] if item["build_year"] is not None else DASH,
            material=html.escape(item["building_material"] or DASH),
            balcony=html.escape(balcony_label(item["balconies_count"],
                                              item["loggias_count"])),
            seller=html.escape(item["seller_label"]),
            calltracking=calltracking,
            badges=badges,
            address=html.escape(item["address"] or DASH),
            phone=phone,
            url=html.escape(item["url"]),
            photo=photo,
            published=fmt_date(item["published_at"]),
            condition=condition,
            newbuilding=newbuilding,
            description=html.escape(item["description_short"] or DASH),
            dynamics_class=dyn_class,
            dynamics=dynamics,
        ))

    if result["items"]:
        summary = "Найдено: %d. Показано: %d." % (result["total"],
                                                  result["count"])
        if fresh:
            summary += " Свежесть: за последние %s." % _span(fresh)
    elif fresh:
        # пусто в окне свежести — подробности говорит заглушка под фильтрами
        summary = "Найдено: 0 (за последние %s)." % _span(fresh)
    else:
        summary = "Ничего не найдено. Измените фильтры."
    if cards:
        body = "\n".join(cards)
    else:
        body = empty_state(db_path, city, rooms, sort, limit, fresh)

    return PAGE.format(
        city_options=_options(cities(db_path), city, "Все города"),
        room_options=_options(room_options(db_path), rooms),
        fresh_options=_fresh_options(fresh),
        studio_selected=" selected" if rooms == "studio" else "",
        asc_selected=" selected" if sort != "price_desc" else "",
        desc_selected=" selected" if sort == "price_desc" else "",
        limit_options="\n      ".join(
            '<option value="%d"%s>%d</option>' %
            (n, " selected" if n == limit else "", n) for n in (10, 20, 30, 50)),
        summary=summary,
        cards=body,
        indicator=alert_indicator(),
    )


# --- Журнал прогонов (/status) ----------------------------------------------

def data_file(name):
    """Файл в data/ рядом с webapp.py, а не в текущем каталоге."""
    return os.path.join(ROOT, "data", name)


def alert_indicator():
    """Строка под заголовком витрины: есть ли тревоги за сутки. Витрина
    открыта всем — поэтому только числа; тексты и журнал прогонов — на
    /status по коду доступа."""
    try:
        counts = alerts.summary(24, path=data_file("alerts.json"))
    except Exception:  # noqa: BLE001 - индикатор не должен ронять страницу
        return ""
    if counts["error"] or counts["warn"]:
        return ('<p class="indicator warn">Тревог за сутки: ошибок %d, '
                'предупреждений %d — <a href="/status">журнал прогонов</a></p>'
                % (counts["error"], counts["warn"]))
    return ('<p class="indicator">Тревог за сутки нет · '
            '<a href="/status">журнал прогонов</a></p>')


def disk_view():
    """Диск для /status и /api/status: занятые проценты (как в df), свободно
    в байтах и порог тревоги (alerts.DISK_THRESHOLD_PCT). None — замера нет."""
    picture = alerts.disk_picture()
    if picture is None:
        return None
    return dict(picture, threshold=alerts.DISK_THRESHOLD_PCT)


def status_view(db_path, limit=60, now=None):
    """Всё, что показывает /status: журнал прогонов и лента тревог
    (runlog.view) плюс база, копия и сводка собственников. База занята
    (конвейер пишет) — страница всё равно откроется, с прочерком."""
    picture = runlog.view(os.path.join(ROOT, "data"), limit=limit, now=now)
    picture["fresh_min"] = None
    picture["disk"] = disk_view()
    try:
        visible = search(db_path, limit=1)["total"]
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            picture["db"] = {
                "listings": conn.execute(
                    "SELECT COUNT(*) FROM listings").fetchone()[0],
                "owners": visible}
        finally:
            conn.close()
        picture["fresh_min"] = watchdog_db.freshness_minutes(db_path)
    except Exception as error:  # noqa: BLE001 - база занята: честный прочерк
        picture["db"] = {"error": "%s: %s" % (type(error).__name__, error)}
    picture["backup_age_h"] = backup_age_hours(db_path)
    picture["backup_name"] = latest_backup(db_path)
    picture["digest"] = daily_digest.load_digest(data_file("digest.json"))
    return picture


def public_status(picture):
    """Открытая часть /api/status — числа и время, без текстов ошибок:
    запрос без кода доступа может отправить кто угодно."""
    last = picture.get("last_run")
    run = None
    if last:
        run = {key: last.get(key) for key in (
            "at", "mode", "dur_s", "status", "new", "queued", "convert",
            "cian_waiting", "yandex")}
        run["planned"] = len(last.get("planned") or [])
        run["collected"] = len(last.get("collected") or [])
    counts = picture["alert_counts"]
    return {
        "generated_at": picture["generated_at"], "runner": picture["runner"],
        "last_run": run, "totals": picture["totals"],
        "alert_counts": {key: counts[key] for key in ("error", "warn", "info")},
        "db": picture.get("db"), "fresh_min": picture.get("fresh_min"),
        "backup_age_h": picture.get("backup_age_h"),
        "disk": picture.get("disk"),
    }


STATUS_STYLE = """
  body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    max-width: 1100px; margin: 0 auto; padding: 1rem; background: #fff;
    color: #1a1a1a; font-size: 16px; line-height: 1.45; }
  h1 { font-size: 1.5rem; margin: .5rem 0 .3rem; }
  h2 { font-size: 1.15rem; margin: 1.5rem 0 .5rem; }
  a { color: #0b57d0; }
  .muted { color: #5b6470; font-size: .9rem; }
  .verdict { padding: .6rem .9rem; border-radius: 10px; font-weight: 600;
    background: #eef4ff; border: 1px solid #c9daf8; }
  .verdict.bad { background: #fff4e5; border-color: #f3c98b; color: #8a4b00; }
  .verdict.worse { background: #fee4e2; border-color: #f5b5b1; color: #b42318; }
  .cards { display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: .7rem; margin: 1rem 0; }
  .card { background: #f7f8fa; border: 1px solid #dfe3e8; border-radius: 12px;
    padding: .7rem .9rem; }
  .card b { display: block; margin-bottom: .2rem; }
  .table { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; font-size: .9rem; }
  th, td { text-align: left; padding: .35rem .5rem;
    border-bottom: 1px solid #dfe3e8; vertical-align: top; }
  th { color: #5b6470; font-weight: 600; white-space: nowrap; }
  td.num { text-align: right; white-space: nowrap; }
  .st { display: inline-block; padding: .05rem .5rem; border-radius: 999px;
    font-size: .8rem; font-weight: 600; white-space: nowrap;
    background: #e7f6ec; color: #067647; }
  .st.warn { background: #fff4e5; color: #8a4b00; }
  .st.fail { background: #fee4e2; color: #b42318; }
  .st.skip, .st.start, .st.info { background: #eef1f5; color: #5b6470; }
  .note { display: block; }
  .note.error { color: #b42318; }
  .note.warn { color: #8a4b00; }
  .note.info { color: #5b6470; }
  ul.feed { list-style: none; padding: 0; }
  ul.feed li { padding: .35rem 0; border-bottom: 1px solid #eceff3; }
  .empty { color: #5b6470; }
  form.inline { display: flex; gap: .5rem; margin: 1rem 0; }
  input, button { font-size: 1rem; padding: .45rem .6rem; border-radius: 8px;
    border: 1px solid #dfe3e8; }
  button { background: #0b57d0; color: #fff; border-color: #0b57d0;
    cursor: pointer; font-weight: 600; }
"""

STATUS_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Журнал прогонов — realtor-service</title>
<style>@STYLE@</style>
</head>
<body>
<h1>Журнал прогонов парсера</h1>
<p class="muted">Обновлено @GENERATED@ МСК · <a href="/status">обновить</a> ·
<a href="/live">лента собственников</a> ·
<a href="/">поиск лотов</a> · <a href="/app">Mini App</a></p>
<p class="verdict @STATE_CLASS@">Конвейер: @STATE_TEXT@</p>
<div class="cards">@CARDS@</div>
<h2>Прогоны <span class="muted">— последние @SHOWN@, новые сверху</span></h2>
<div class="table">@RUNS@</div>
<h2>Тревоги <span class="muted">@ALERT_TOTALS@</span></h2>
@ALERTS@
<h2 id="digest">Сводка собственников за 24 часа</h2>
@DIGEST@
</body>
</html>
"""

STATUS_LOGIN = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Журнал прогонов — вход — realtor-service</title>
<style>@STYLE@</style>
</head>
<body>
<h1>Журнал прогонов парсера</h1>
<p>Страница открыта только по коду доступа — тот же, что в Mini App:
на ней тексты ошибок и сводка собственников.</p>
@MESSAGE@
<form class="inline" method="post" action="/status">
  <input type="password" name="code" placeholder="код доступа"
         autocomplete="current-password" autofocus required>
  <button type="submit">Войти</button>
</form>
</body>
</html>
"""

STATE_CLASS = {"ok": "", "busy": "", "silent": "bad", "unknown": "bad",
               "down": "worse", "stuck": "worse"}


def _duration(seconds):
    seconds = max(0, runlog.to_int(seconds))
    if seconds < 60:
        return "%d с" % seconds
    return "%d мин %02d с" % divmod(seconds, 60)


def _badge(status):
    status = status if status in runlog.STATUS_LABELS else "ok"
    label = runlog.STATUS_LABELS[status]
    return '<span class="st %s">%s</span>' % (
        "" if status == "ok" else status, html.escape(label))


def _notes_html(notes, more=0):
    out = []
    for note in notes or []:
        if not isinstance(note, dict):
            continue
        level = note.get("level")
        level = level if level in ("error", "warn", "info") else "info"
        times = runlog.to_int(note.get("n"))
        out.append('<span class="note %s">%s%s</span>' % (
            level, html.escape(str(note.get("text") or "")),
            " ×%d" % times if times > 1 else ""))
    if runlog.to_int(more):
        out.append('<span class="note info">ещё замечаний: %d</span>'
                   % runlog.to_int(more))
    return "".join(out)


def _run_row(row):
    when = runlog.fmt_msk(runlog.parse_time(row.get("at")))
    lead = "%s %s" % (when, _badge(row.get("status")))
    kind = row.get("kind")
    if kind != "cycle":
        what = {"morning": "утренний прогон", "start": "запуск конвейера"
                }.get(kind, kind or "—")
        return [lead, html.escape(what), DASH, DASH, DASH, DASH, DASH, DASH,
                html.escape(str(row.get("text") or DASH))]
    planned = row.get("planned") or []
    collected = list(row.get("collected") or [])
    what = "%s: %s" % ("ночь" if row.get("mode") == "night" else "день",
                       "все %d гор." % len(planned) if row.get("mode") == "night"
                       else "%d гор." % len(planned))
    cities = ", ".join(str(city) for city in collected[:6])
    if len(collected) > 6:
        cities += " и ещё %d" % (len(collected) - 6)
    yandex = row.get("yandex") if isinstance(row.get("yandex"), dict) else {}
    pages = "%d / %d" % (runlog.to_int(yandex.get("pages")),
                         runlog.to_int(yandex.get("blocked"))) \
        if runlog.to_int(yandex.get("cities")) else DASH
    notes = _notes_html(row.get("notes"), row.get("notes_more"))
    if row.get("error"):
        notes = ('<span class="note error">%s</span>'
                 % html.escape(str(row["error"]))) + notes
    if runlog.to_int(row.get("cian_waiting")):
        notes += ('<span class="note warn">ЦИАН: городов ждут своей очереди —'
                  ' %d</span>' % runlog.to_int(row.get("cian_waiting")))
    return [lead, html.escape(what), _duration(row.get("dur_s")),
            html.escape(cities) if cities else DASH,
            runlog.to_int(row.get("new")),
            {"ok": "ок", "fail": "сбой"}.get(row.get("convert"), DASH),
            runlog.to_int(row.get("queued")), pages, notes or DASH]


RUNS_HEAD = ("<table><tr><th>Время МСК</th><th>Что</th><th>Длился</th>"
             "<th>Города собраны</th><th class=\"num\">Новых лотов</th>"
             "<th>В базу</th><th class=\"num\">Собственников в очередь</th>"
             "<th>Яндекс: страниц / капча</th><th>Замечания</th></tr>")


def _runs_html(rows):
    if not rows:
        return '<p class="empty">Прогонов ещё не записано.</p>'
    out = [RUNS_HEAD]
    for row in rows:
        cells = "".join('<td class="%s">%s</td>' % (
            "num" if index in (4, 6) else "", cell)
            for index, cell in enumerate(_run_row(row)))
        out.append("<tr>%s</tr>" % cells)
    out.append("</table>")
    return "".join(out)


def _cards_html(picture):
    db = picture.get("db") or {}
    if db.get("error"):
        base = "ошибка: %s" % html.escape(str(db["error"]))
    else:
        base = "лотов %s · собственников %s" % (db.get("listings", DASH),
                                                db.get("owners", DASH))
    fresh = picture.get("fresh_min")
    base += "<br>свежесть: %s" % (
        DASH if fresh is None else runlog.fmt_age(fresh))
    age = picture.get("backup_age_h")
    copy = "%s назад" % (DASH if age is None else runlog.fmt_age(age * 60))
    if picture.get("backup_name"):
        copy += '<br><span class="muted">%s</span>' % html.escape(
            str(picture["backup_name"]))
    totals = picture["totals"]
    digest = picture.get("digest") or {}
    if digest:
        extra = ""
        if runlog.to_int(digest.get("over_limit")):
            extra = ", сверх лимита %d" % runlog.to_int(digest["over_limit"])
        summary = "%s · собственников %d%s" % (
            runlog.fmt_msk(runlog.parse_time(digest.get("at"))),
            runlog.to_int(digest.get("count")), extra)
    else:
        summary = "ещё не записывалась"
    disk = picture.get("disk")
    if not disk:
        space = "замер недоступен"
    else:
        space = "занято %d %% · свободно %d МБ<br>порог тревоги %d %%%s" % (
            disk["pct"], int(disk["free"]) // 1048576, disk["threshold"],
            ' — <span class="note warn">порог достигнут</span>'
            if disk["pct"] >= disk["threshold"] else "")
    cards = [
        ("База", base), ("Копия базы", copy), ("Диск сервера", space),
        ("За сутки", "прогонов %d · сбоев %d<br>новых лотов %d · "
         "собственников в очередь %d" % (
             totals["runs"], totals["failed"], totals["new"],
             totals["queued"])),
        ("Сводка за 24 часа", summary),
    ]
    return "".join('<div class="card"><b>%s</b>%s</div>' % card
                   for card in cards)


def _alerts_html(picture):
    counts = picture["alert_counts"]
    total = "за сутки: ошибок %d, предупреждений %d, сообщений %d" % (
        counts["error"], counts["warn"], counts["info"])
    if not picture["alerts"]:
        return total, '<p class="empty">Тревог нет.</p>'
    out = ['<ul class="feed">']
    for item in picture["alerts"]:
        level = item.get("level")
        label = {"error": "ошибка", "warn": "предупреждение",
                 "info": "сообщение"}.get(level, "сообщение")
        repeats = runlog.to_int(item.get("repeats"))
        out.append('<li>%s %s МСК — <span class="note">%s</span>%s</li>' % (
            _badge("fail" if level == "error" else
                   "warn" if level == "warn" else "info"),
            runlog.fmt_msk(runlog.parse_time(item.get("last_at")
                                             or item.get("at"))),
            html.escape(str(item.get("text") or "")),
            " (повторов: %d)" % repeats if repeats else ""))
    out.append("</ul>")
    return total, "".join(out)


def _digest_html(digest):
    items = digest.get("items") if digest else None
    if not items:
        return ('<p class="empty">Сводка ещё не записана — или за сутки не было '
                'новых собственников.</p>')
    out = ['<ul class="feed">']
    for item in items[:40]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        link = (' · <a href="%s" target="_blank" rel="noopener noreferrer">'
                'объявление</a>' % html.escape(url, quote=True)) \
            if url.startswith(("http://", "https://")) else ""
        try:
            area = fmt_area(float(item.get("area")))
        except (TypeError, ValueError):
            area = DASH
        price = item.get("price")
        price = (fmt_price(price) if isinstance(price, (int, float))
                 and not isinstance(price, bool) else DASH)
        title = str(item.get("title") or "").strip()
        out.append("<li>[%s] %s · %s · %s%s%s</li>" % (
            html.escape(str(item.get("city") or DASH)),
            html.escape(str(item.get("rooms") or DASH)) + "-комн.",
            area, price,
            " · " + html.escape(title[:160]) if title else "", link))
    out.append("</ul>")
    return "".join(out)


def _fill(template, values):
    """@NAME@ в шаблоне -> значение. Один проход: подставленный текст (тревога,
    ошибка) сам по себе подставку не вызывает."""
    return re.sub(r"@([A-Z_]+)@",
                  lambda match: str(values.get(match.group(1), match.group(0))),
                  template)


def render_status(picture):
    state = (picture.get("runner") or {}).get("state") or "unknown"
    alert_total, alerts_html = _alerts_html(picture)
    return _fill(STATUS_PAGE, {
        "STYLE": STATUS_STYLE,
        "GENERATED": runlog.fmt_msk(runlog.parse_time(picture["generated_at"])),
        "STATE_CLASS": STATE_CLASS.get(state, "bad"),
        "STATE_TEXT": html.escape(
            str((picture.get("runner") or {}).get("text") or "—")),
        "CARDS": _cards_html(picture),
        "SHOWN": len(picture["runs"]),
        "RUNS": _runs_html(picture["runs"]),
        "ALERT_TOTALS": html.escape(alert_total),
        "ALERTS": alerts_html,
        "DIGEST": _digest_html(picture.get("digest")),
    })


def render_status_login(message=""):
    block = ""
    if message:
        block = '<p class="verdict worse">%s</p>' % html.escape(message)
    return _fill(STATUS_LOGIN, {"STYLE": STATUS_STYLE, "MESSAGE": block})


def object_check(db_path, url, flat, refresh=False):
    """Карточка Росреестра для лота из базы: адрес, площадь, этаж и кадастровый
    номер (если он есть в объявлении) берутся из строки лота. Возвращает
    (код HTTP, тело): 200 — карточка, 404 — лота нет, 422 — проверять нечего."""
    if not url:
        return 422, {"error": "не указан лот"}
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        row = conn.execute(
            "SELECT city, address, cadastral_number, "
            "COALESCE(total_area, area) AS total_area, "
            "COALESCE(floor_number, floor) AS floor_number "
            "FROM listings WHERE url = ?", (url,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return 404, {"error": "лот не найден в базе"}
    city, address, cadnum, area, floor = row
    address = str(address or "").strip()
    if not address or address in ("-", DASH):
        if not rosreestr.valid_cadnum(cadnum):
            return 422, {"error": "в лоте нет адреса — проверка невозможна"}
    elif city and str(city).lower() not in address.lower():
        address = "%s, %s" % (city, address)
    result = rosreestr.check(db_path, address, flat, declared_area=area,
                             declared_floor=floor, refresh=refresh, cadnum=cadnum)
    return 200, {"html": livefeed.object_card_html(result), "result": result}


# --- HTTP -------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    db_path = DEFAULT_DB
    _app = None

    @property
    def app(self):
        """Mini App (miniapp.App) — тот же процесс и порт, что и поиск.
        Создаётся лениво и один раз на базу."""
        if Handler._app is None or Handler._app.db_path != self.db_path:
            import miniapp
            Handler._app = miniapp.App(self.db_path)
        return Handler._app

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] %s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body, content_type, cookie=None, location=None,
              no_store=False):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
            self.send_header("Cache-Control", "no-store")
        if location:
            self.send_header("Location", location)
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urlparse(self.path)
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if parsed.path == "/healthz":
                self._healthz()
            elif parsed.path == "/health":
                # живость процесса: 200 "ok" без обращения к базе — для внешних
                # проверок, которые стучатся в /health (не /healthz)
                self._send(200, "ok", "text/plain")
            elif parsed.path == "/api/search":
                self._api_search(params)
            elif parsed.path == "/app":
                import miniapp
                self._send(200, miniapp.PAGE, "text/html")
            elif parsed.path.startswith("/api/app/"):
                status, body = self.app.handle_get(
                    parsed.path[len("/api/app/"):], parse_qs(parsed.query),
                    self.headers.get("Cookie"))
                self._send(status, json.dumps(body, ensure_ascii=False),
                           "application/json")
            elif parsed.path == "/status":
                self._status_page(params)
            elif parsed.path == "/api/status":
                self._api_status()
            elif parsed.path == "/live":
                self._live_page(params)
            elif parsed.path == "/api/live":
                self._api_live(params)
            elif parsed.path == "/digest":
                # сводка собственников показывается в журнале прогонов
                self._send(303, "сводка — на странице журнала прогонов",
                           "text/plain", location="/status#digest")
            elif parsed.path in ("/", "/index.html"):
                self._send(200, render_page(self.db_path, params), "text/html")
            else:
                self._send(404, "не найдено", "text/plain")
        except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
            self._send(500, "ошибка: %s" % error, "text/plain")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/status":
            try:
                self._status_login()
            except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
                self._send(500, "ошибка: %s" % error, "text/plain")
            return
        if parsed.path == "/live":
            try:
                self._login("/live", livefeed.render_login)
            except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
                self._send(500, "ошибка: %s" % error, "text/plain")
            return
        if parsed.path == "/api/object-check":
            try:
                self._api_object_check()
            except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
                self._send(500, "ошибка: %s" % error, "text/plain")
            return
        if not parsed.path.startswith("/api/app/"):
            self._send(404, "не найдено", "text/plain")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if 0 < length <= 4096 else b""
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                payload = {}
            status, body, cookie = self.app.handle_post(
                parsed.path[len("/api/app/"):], payload,
                self.headers.get("Cookie"), self.client_address[0])
            self._send(status, json.dumps(body, ensure_ascii=False),
                       "application/json", cookie)
        except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
            self._send(500, "ошибка: %s" % error, "text/plain")

    def _healthz(self):
        try:
            conn = sqlite3.connect(self.db_path, timeout=5)
            try:
                listings = conn.execute(
                    "SELECT COUNT(*) FROM listings").fetchone()[0]
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                conn.close()
            # свежесть — наружная проверка (workflow site-check) одним запросом
            # видит, что парсер перестал обновлять базу; None — данных нет
            fresh = watchdog_db.freshness_minutes(self.db_path)
            # диск — процент занятого как в df (порог тревоги alerts.DISK_THRESHOLD_PCT)
            disk = alerts.disk_picture()
            body = {"status": "ok", "db": os.path.basename(self.db_path),
                    "listings": listings, "journal_mode": journal,
                    "fresh_min": round(fresh, 1) if fresh is not None else None,
                    "backup_age_h": backup_age_hours(self.db_path),
                    "disk_pct": disk["pct"] if disk else None}
            self._send(200, json.dumps(body, ensure_ascii=False),
                       "application/json")
        except Exception as error:  # noqa: BLE001 - healthz говорит правду
            body = {"status": "error", "db": os.path.basename(self.db_path),
                    "error": str(error)}
            self._send(503, json.dumps(body, ensure_ascii=False),
                       "application/json")

    def _api_search(self, params):
        rooms = params.get("rooms") or None
        if rooms and rooms != "studio" and not str(rooms).isdigit():
            self._send(400, json.dumps({"error": "rooms: ожидается число или studio"},
                                       ensure_ascii=False), "application/json")
            return
        try:
            limit = int(params.get("limit") or 20)
        except ValueError:
            limit = 20
        # fresh — окно свежести в часах; all или без параметра — без окна
        fresh = str(params.get("fresh") or "")
        fresh_hours = None
        if fresh and fresh != "all":
            if not fresh.isdigit() or not 1 <= int(fresh) <= MAX_FRESH_H:
                self._send(400, json.dumps(
                    {"error": "fresh: ожидается число часов или all"},
                    ensure_ascii=False), "application/json")
                return
            fresh_hours = int(fresh)
        result = search(self.db_path, city=params.get("city") or None,
                        rooms=rooms, sort=params.get("sort") or "price_asc",
                        limit=limit, fresh_hours=fresh_hours)
        self._send(200, json.dumps(result, ensure_ascii=False), "application/json")

    # --- журнал прогонов (/status) -------------------------------------------
    # Полная страница — только по коду доступа (тот же, что в Mini App): на ней
    # тексты ошибок и сводка собственников. Открытый /api/status — числа.

    def _client_ip(self):
        # за nginx все клиенты видны как 127.0.0.1 — верим адресу, который
        # передал nginx (X-Real-IP); счётчик неверных кодов — на адрес
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def _read_payload(self):
        """Тело запроса -> (словарь, пришло ли JSON). Форма или JSON."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if 0 < length <= 4096 else b""
            text = raw.decode("utf-8")
            if "json" in (self.headers.get("Content-Type") or "").lower():
                loaded = json.loads(text or "{}")
                return (loaded if isinstance(loaded, dict) else {}), True
            return {k: v[0] for k, v in parse_qs(text).items()}, False
        except (ValueError, UnicodeDecodeError):
            return {}, False

    def _status_page(self, params):
        if self.app.session_from_cookie(self.headers.get("Cookie")) is None:
            self._send(401, render_status_login(), "text/html", no_store=True)
            return
        try:
            limit = max(10, min(200, int(params.get("limit") or 60)))
        except ValueError:
            limit = 60
        self._send(200, render_status(status_view(self.db_path, limit=limit)),
                   "text/html", no_store=True)

    def _api_status(self):
        picture = status_view(self.db_path, limit=1)
        self._send(200, json.dumps(public_status(picture),
                                   ensure_ascii=False),
                   "application/json", no_store=True)

    def _status_login(self):
        """Вход на /status по коду доступа: форма (code=…) или JSON."""
        self._login("/status", render_status_login)

    def _login(self, redirect_to, render):
        """Вход по коду доступа (тот же, что в Mini App): форма или JSON.
        Успех — cookie сессии и переход на рабочую страницу."""
        payload, as_json = self._read_payload()
        status, body, cookie = self.app.login(
            {"code": str(payload.get("code") or "")}, self._client_ip())
        if as_json:
            self._send(status, json.dumps(body, ensure_ascii=False),
                       "application/json", cookie=cookie, no_store=True)
        elif status == 200:
            self._send(303, "вход выполнен", "text/plain", cookie=cookie,
                       location=redirect_to)
        else:
            self._send(status, render(
                str(body.get("error") or "вход не выполнен")),
                "text/html", no_store=True)

    # --- лента новых собственников (/live) -----------------------------------
    # Рабочая страница Людмилы (24.12.2026, блок 3): по коду доступа, на ней
    # телефоны собственников. Обновление — долгий опрос /api/live: сервер
    # держит запрос, пока в базе не появится новая строка, максимум
    # LONG_POLL_SEC (меньше proxy_read_timeout nginx).

    def _live_args(self, params):
        tab = str(params.get("tab") or livefeed.TABS[0]["id"])
        if tab not in livefeed.TAB_LABELS:
            tab = livefeed.TABS[0]["id"]
        city = str(params.get("city") or livefeed.DEFAULT_CITY).strip()[:60] \
            or livefeed.DEFAULT_CITY
        return tab, city

    def _live_page(self, params):
        if self.app.session_from_cookie(self.headers.get("Cookie")) is None:
            self._send(401, livefeed.render_login(), "text/html", no_store=True)
            return
        tab, city = self._live_args(params)
        self._send(200, livefeed.render_page(
            livefeed.build(self.db_path, tab=tab, city=city)),
            "text/html", no_store=True)

    def _api_live(self, params):
        if self.app.session_from_cookie(self.headers.get("Cookie")) is None:
            self._send(401, json.dumps({"error": "нужен код доступа"},
                                       ensure_ascii=False), "application/json",
                       no_store=True)
            return
        tab, city = self._live_args(params)
        try:
            since = int(params.get("since") or -1)
        except ValueError:
            since = -1
        deadline = time.time() + livefeed.LONG_POLL_SEC
        # since — метка, которую клиент уже видел; пока в базе не появилось
        # новой строки, ждём, проверяя мгновенным MAX(rowid)
        while since >= 0 and livefeed.version(self.db_path) == since:
            left = deadline - time.time()
            if left <= 0:
                break
            time.sleep(min(livefeed.POLL_TICK, left))
        feed = livefeed.build(self.db_path, tab=tab, city=city)
        self._send(200, json.dumps(feed, ensure_ascii=False),
                   "application/json", no_store=True)

    # --- «Проверить объект»: публичная карточка Росреестра (блок 4.3 и 4.5) ---
    # Номер квартиры вводит риэлтор: в адресе объявления его нет. Данные —
    # бесплатные публичные сервисы Росреестра (rosreestr.py); карточку рендерит
    # сервер, страница вставляет её готовой. Вход — та же сессия, что /live.

    def _api_object_check(self):
        if self.app.session_from_cookie(self.headers.get("Cookie")) is None:
            self._send(401, json.dumps({"error": "нужен код доступа"},
                                       ensure_ascii=False), "application/json",
                       no_store=True)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if 0 < length <= 4096 else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        status, body = object_check(
            self.db_path, str(payload.get("url") or "")[:500],
            str(payload.get("flat") or "")[:8],
            refresh=payload.get("refresh") is True)
        self._send(status, json.dumps(body, ensure_ascii=False),
                   "application/json", no_store=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1
    # Схема актуальна до первого запроса (call_log для «Первого звонка»).
    conn = sqlite3.connect(args.db, timeout=30)
    try:
        db_schema.ensure(conn)
    finally:
        conn.close()
    Handler.db_path = args.db
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("Поиск: http://%s:%d/  (API: /api/search, база: %s)" %
          (args.host, args.port, os.path.abspath(args.db)))
    print("Mini App: http://%s:%d/app  (код доступа: FREE_CODE)" %
          (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
