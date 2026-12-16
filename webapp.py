# -*- coding: utf-8 -*-
"""Поиск по базе лотов: GET /api/search + страница с карточками.

Запуск:
    python webapp.py --db listings.db --port 8000
    python webapp.py --db data/listings_backup_20261130.sqlite --port 8000

API:
    GET /api/search?city=<город>&rooms=<n|studio>&sort=price_asc|price_desc&limit=10..50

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import db_schema
import watchdog_db
from owner_classifier import OWNER_SQL

DEFAULT_DB = os.environ.get("LISTINGS_DB", os.path.join(ROOT, "listings.db"))
DASH = "—"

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

def _filters(city, rooms, also_urls=None):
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
           only_urls=None, first_urls=None, also_urls=None):
    """only_urls — отдавать только эти лоты (пустой список — ничего);
    first_urls — эти лоты первыми при любой сортировке; also_urls — показать
    и эти лоты «не знаем». Всё это нужно только Mini App (контакт
    собственника); открытые / и /api/search параметров не задают."""
    limit = max(1, min(50, int(limit or 20)))
    order = "price IS NULL, price DESC" if sort == "price_desc" \
        else "price IS NULL, price ASC"
    where, params = _filters(city, rooms, also_urls)
    if only_urls is not None:
        if not only_urls:
            return {"total": 0, "count": 0, "limit": limit, "city": city,
                    "rooms": rooms, "sort": sort, "items": []}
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
            "city": city, "rooms": rooms, "sort": sort, "items": items}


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


def backup_age_hours(db_path):
    """Сколько часов назад сделана свежая копия базы — утренний прогон кладёт
    её в backups/ рядом с базой. None — копий нет. Наружная проверка (site-check)
    так видит, что утренний прогон перестал делать копии: оповещения с сервера
    не уходят (Telegram не используется с 09.12.2026), тревога пишется в ленту
    сайта (alerts.py)."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    try:
        stamps = [os.path.getmtime(os.path.join(folder, name))
                  for name in os.listdir(folder)
                  if name.startswith("listings_backup_")]
    except OSError:
        return None
    if not stamps:
        return None
    return round((time.time() - max(stamps)) / 3600.0, 2)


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
  a {{ color: var(--accent); }}
</style>
</head>
<body>
<h1>Поиск лотов</h1>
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

    result = search(db_path, city=city, rooms=rooms, sort=sort, limit=limit)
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

    summary = "Найдено: %d. Показано: %d." % (result["total"], result["count"])
    if not result["items"]:
        summary = "Ничего не найдено. Измените фильтры."

    return PAGE.format(
        city_options=_options(cities(db_path), city, "Все города"),
        room_options=_options(room_options(db_path), rooms),
        studio_selected=" selected" if rooms == "studio" else "",
        asc_selected=" selected" if sort != "price_desc" else "",
        desc_selected=" selected" if sort == "price_desc" else "",
        limit_options="\n      ".join(
            '<option value="%d"%s>%d</option>' %
            (n, " selected" if n == limit else "", n) for n in (10, 20, 30, 50)),
        summary=summary,
        cards="\n".join(cards) if cards else "<p class=\"muted\">Пусто.</p>",
    )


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

    def _send(self, status, body, content_type, cookie=None):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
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
            elif parsed.path in ("/", "/index.html"):
                self._send(200, render_page(self.db_path, params), "text/html")
            else:
                self._send(404, "не найдено", "text/plain")
        except Exception as error:  # noqa: BLE001 - отдаём ошибку, а не молчим
            self._send(500, "ошибка: %s" % error, "text/plain")

    def do_POST(self):
        parsed = urlparse(self.path)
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
            body = {"status": "ok", "db": os.path.basename(self.db_path),
                    "listings": listings, "journal_mode": journal,
                    "fresh_min": round(fresh, 1) if fresh is not None else None,
                    "backup_age_h": backup_age_hours(self.db_path)}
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
        result = search(self.db_path, city=params.get("city") or None,
                        rooms=rooms, sort=params.get("sort") or "price_asc",
                        limit=limit)
        self._send(200, json.dumps(result, ensure_ascii=False), "application/json")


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
