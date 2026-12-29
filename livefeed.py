# -*- coding: utf-8 -*-
"""Лента новых собственников /live (24.12.2026, блок 3 «Скорость»).

Рабочая страница Людмилы: вкладка держится открытой в рабочие часы, лента
сама поднимает наверх каждый лот, как только он оказался в базе (долгий
опрос /api/live — без внешних сервисов), непрочитанное подсвечено, по
желанию браузер показывает уведомление. Открыта только по коду доступа
(та же сессия, что /status и Mini App).

Вкладки по возрасту лота — время публикации, а если его нет — время
обнаружения:
- «Новые» — до 24 часов (3.2);
- «Архив: вероятно занят (Этажи)» — 24–72 часа (3.3);
- «Вторая волна» — 3–10 суток (3.4).

Каждому лоту — индикатор чистоты (lotquality) и балл скоринга (scoring).
Запросы идут по индексам (idx_listings_city_age, idx_listings_phone,
idx_price_history_listing): сервер маленький, и обход таблицы здесь
недопустим — то же касается длительного опроса, который проверяет
изменения одним мгновенным запросом MAX(rowid).
"""
import html
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import lotquality
import scoring
from owner_classifier import OWNER_SQL

DEFAULT_CITY = "Одинцово"
MAX_AGE_H = 240.0          # вторая волна — до 10 суток
LIMIT = 100
LONG_POLL_SEC = 25.0       # меньше proxy_read_timeout nginx (60 с)
POLL_TICK = 2.0
# строки времени в базе — ISO UTC, но встречается и сдвиг МСК: окно в SQL
# берём с запасом, а возраст считаем в Python по распарсенной дате
WINDOW_MARGIN_H = 6.0

TABS = (
    {"id": "new", "label": "Новые", "min": 0.0, "max": lotquality.STALE_H,
     "hint": "до 24 часов с публикации — звать первыми"},
    {"id": "archive", "label": "Архив: вероятно занят (Этажи)",
     "min": lotquality.STALE_H, "max": lotquality.WAVE_H,
     "hint": "старше суток: конкуренты уже работали с собственником"},
    {"id": "wave", "label": "Вторая волна", "min": lotquality.WAVE_H,
     "max": MAX_AGE_H,
     "hint": "3–10 суток: не продан и не взят — возможно, не сработались"},
)
TAB_LABELS = {tab["id"]: tab["label"] for tab in TABS}
MSK = timezone(timedelta(hours=3))

AGE_SQL = "COALESCE(published_at, detected_at)"
FEED_FIELDS = (
    "url, city, price, rooms, deal_flags, "
    "COALESCE(total_area, area) AS total_area, "
    "COALESCE(floor_number, floor) AS floor_number, "
    "COALESCE(floors_count, floors_total) AS floors_count, "
    "address, phone, published_at, detected_at, last_seen, "
    "is_by_homeowner, is_owner, author_type, description_short, source")
WINDOW_SQL = ("SELECT " + FEED_FIELDS + " FROM listings INDEXED BY idx_listings_city_age "
              "WHERE city = ? AND " + OWNER_SQL + " AND price IS NOT NULL AND "
              + AGE_SQL + " >= ?")


def parse_iso(value):
    """ISO-строка базы -> datetime UTC; нет или мусор -> None."""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _now(now=None):
    return datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)


def msk(iso):
    moment = parse_iso(iso)
    return moment.astimezone(MSK).strftime("%d.%m %H:%M") if moment else ""


def ago(iso, now=None):
    """«10 мин назад» / «3 ч назад» / «2 сут назад»; даты нет — прочерк."""
    moment = parse_iso(iso)
    if moment is None:
        return "—"
    minutes = max(0, (_now(now) - moment).total_seconds() / 60.0)
    if minutes < 1:
        return "только что"
    if minutes < 60:
        return "%d мин назад" % round(minutes)
    if minutes < 48 * 60:
        return "%d ч назад" % round(minutes / 60.0)
    return "%d сут назад" % round(minutes / 1440.0)


def fmt_price(value):
    return "{:,.0f}".format(float(value)).replace(",", " ") + " ₽" \
        if value else ""


def fmt_num(value):
    try:
        return ("%.1f" % float(value)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return ""


def rooms_label(rooms, flags):
    if rooms not in (None, ""):
        return "%s-комн." % rooms
    if "студия" in (flags or ""):
        return "студия"
    return ""


def tel_href(phone):
    """Номер для кнопки «Позвонить»: +7 и цифры; мусор — как есть."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 10:
        return "tel:+7" + digits
    if len(digits) == 11 and digits[0] in "78":
        return "tel:+7" + digits[1:]
    return "tel:" + digits if digits else ""


def short_address(address, city):
    """«Россия, Московская область, Одинцово, ул. Можайская, 7» → «ул. Можайская, 7»:
    в ленте город и так известен, длинный префикс съедает строку."""
    text = str(address or "").strip()
    for prefix in ("Россия, Московская область, %s, " % city,
                   "Московская область, %s, " % city, "%s, " % city,
                   "Россия, Московская область, ", "Россия, "):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def tab_of(name):
    for tab in TABS:
        if tab["id"] == name:
            return tab
    return TABS[0]


def version(db_path):
    """Метка изменений ленты: номер последней строки таблицы. Новый лот
    получает новый номер, запрос мгновенный (последняя страница таблицы)."""
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        return conn.execute("SELECT MAX(rowid) FROM listings").fetchone()[0] or 0
    finally:
        conn.close()


def _tab_for(hours):
    for tab in TABS:
        if tab["min"] < hours <= tab["max"] or (tab["min"] == 0 and hours == 0):
            return tab
    return None


def _phone_counts(conn, phones):
    counts = {}
    phones = sorted(set(phone for phone in phones if phone))
    for start in range(0, len(phones), 200):
        chunk = phones[start:start + 200]
        marks = ",".join("?" * len(chunk))
        for phone, count in conn.execute(
                "SELECT phone, COUNT(*) FROM listings WHERE phone IN (" + marks
                + ") GROUP BY phone", chunk):
            counts[phone] = count
    return counts


def _price_drops(conn, urls):
    drops = {}
    for start in range(0, len(urls), 200):
        chunk = urls[start:start + 200]
        marks = ",".join("?" * len(chunk))
        points = {}
        for url, price, captured in conn.execute(
                "SELECT listing_id, price, captured_at FROM price_history "
                "WHERE listing_id IN (" + marks + ") ORDER BY captured_at ASC",
                chunk):
            points.setdefault(url, []).append(price)
        for url, values in points.items():
            if len(values) >= 2 and values[-1] < values[0] and values[0]:
                drops[url] = {"from": values[0], "to": values[-1],
                              "percent": round((1 - values[-1] / values[0]) * 100)}
    return drops


def _item(row, shared, median, drop, now):
    lot = dict(row)
    hours = lotquality.age_hours(lot, now)
    quality = lotquality.cleanliness(lot, shared=shared, now=now)
    score = scoring.score_lot(lot, median=median, shared=shared, now=now)
    published, detected = parse_iso(lot["published_at"]), parse_iso(lot["detected_at"])
    latency = None
    if published and detected:
        latency = round((detected - published).total_seconds() / 60.0)
    parts = [rooms_label(lot["rooms"], lot.get("deal_flags"))]
    if lot["total_area"]:
        parts.append(fmt_num(lot["total_area"]) + " м²")
    parts.append(fmt_price(lot["price"]))
    item = {
        "url": lot["url"],
        "city": lot["city"],
        "price": lot["price"],
        "rooms": rooms_label(lot["rooms"], lot.get("deal_flags")),
        "total_area": lot["total_area"],
        "floor_number": lot.get("floor_number"),
        "floors_count": lot.get("floors_count"),
        "address": short_address(lot.get("address"), lot["city"]),
        "phone": lot.get("phone") or "",
        "tel": tel_href(lot.get("phone")),
        "published_at": lot["published_at"],
        "detected_at": lot["detected_at"],
        "published_msk": msk(lot["published_at"]) or "",
        "age_hours": None if hours is None else round(hours, 1),
        "latency_min": latency,
        "seen_ago": ago(lot["last_seen"], now),
        "score": score,
        "quality": quality,
        "price_drop": drop,
        "description_short": (lot.get("description_short") or "").strip()[:300],
        "source": lot.get("source") or "",
        "summary": ", ".join(part for part in parts if part),
    }
    return item


def build(db_path, tab="new", city=DEFAULT_CITY, now=None, limit=LIMIT):
    """Лента одной вкладки: лоты вкладки, счётчики всех вкладок, метка версии."""
    tab = tab_of(tab)
    limit = max(1, min(LIMIT, int(limit or LIMIT)))
    moment = _now(now)
    since = (moment - timedelta(hours=MAX_AGE_H + WINDOW_MARGIN_H)).isoformat()
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute(WINDOW_SQL, (city, since))]
        phones = _phone_counts(conn, [row.get("phone") for row in rows])
        drops = _price_drops(conn, [row["url"] for row in rows])
        stamp = conn.execute("SELECT MAX(rowid) FROM listings").fetchone()[0] or 0
    finally:
        conn.close()

    buckets = {name: [] for name in TAB_LABELS}
    skipped = 0
    medians = scoring.medians(db_path, city, now)
    for row in rows:
        hours = lotquality.age_hours(row, now)
        bucket = _tab_for(hours) if hours is not None else None
        if bucket is None:
            skipped += 1
            continue
        shared = max(0, phones.get(row.get("phone") or "", 1) - 1)
        buckets[bucket["id"]].append(_item(
            row, shared, scoring.median_for(medians, row.get("rooms")),
            drops.get(row["url"]), now))
    for items in buckets.values():
        items.sort(key=lambda item: (item["age_hours"] is None,
                                     item["age_hours"] or 0.0, item["url"]))
    selected = buckets[tab["id"]]
    feed = {
        "tab": tab["id"], "city": city, "label": tab["label"],
        "generated_at": moment.isoformat(),
        "generated_msk": moment.astimezone(MSK).strftime("%d.%m %H:%M:%S"),
        "version": stamp,
        "counts": {name: len(items) for name, items in buckets.items()},
        "tabs": [{"id": entry["id"], "label": entry["label"],
                  "hint": entry["hint"], "count": len(buckets[entry["id"]])}
                 for entry in TABS],
        "total": len(selected),
        "shown": min(len(selected), limit),
        "skipped": skipped,
        "items": selected[:limit],
        "long_poll_sec": LONG_POLL_SEC,
    }
    feed["cards_html"] = "".join(card_html(item) for item in feed["items"])
    return feed


# --- Страница ---------------------------------------------------------------

def card_html(item):
    quality, score, drop = item["quality"], item["score"], item["price_drop"]
    facts = []
    if item["total_area"]:
        facts.append("%s м²" % fmt_num(item["total_area"]))
    per_m2 = score.get("price_m2")
    if per_m2:
        facts.append("%s ₽/м²" % fmt_price(per_m2)[:-2])
    if item["tel"]:
        call = ('<a class="call" href="%s">Позвонить</a>'
                % html.escape(item["tel"], quote=True))
    else:
        call = '<span class="nophone">телефона нет в объявлении</span>'
    latency = ""
    if item["latency_min"] is not None and item["latency_min"] >= 0:
        latency = " · в базе через %d мин после публикации" % item["latency_min"]
    cut = ""
    if drop:
        cut = ('<div class="cut">снижение цены: %s → %s (−%d %%)</div>'
               % (fmt_price(drop["from"]), fmt_price(drop["to"]),
                  drop["percent"]))
    address = html.escape(item["address"]) if item["address"] else \
        "<span class=\"muted\">адрес в объявлении</span>"
    description = (item.get("description_short") or "").strip()
    description = html.escape(description[:300])
    return (
        '<article class="lot q-{status}" data-url="{url}">'
        '<div class="top"><span class="price">{price}</span>'
        '<span class="rooms">{rooms}</span><span class="muted">{facts}</span>'
        '<span class="score s{level}" title="свежесть {fresh} · цена {priced} · '
        'данные лота {offer}{penalty}">{label} · {points}</span></div>'
        '<div class="addr">{address}</div>'
        '<div class="muted">этаж {floor} из {floors} · опубликован {published}'
        ' ({age}){latency} · виден в сборе: {seen}</div>'
        '<div class="quality {status}">{qlabel}: {reason}</div>'
        '<div class="actions">{call}{check}'
        '<a class="open" href="{url}" target="_blank" rel="noopener">'
        'Объявление на {source} ↗</a></div>'
        '<div class="object-slot"></div>{cut}{desc}'
        '</article>'
    ).format(
        status=quality["status"], url=html.escape(item["url"], quote=True),
        price=fmt_price(item["price"]), rooms=html.escape(item["rooms"]),
        facts=" · ".join(html.escape(fact) for fact in facts),
        level=3 if score["points"] >= 75 else 2 if score["points"] >= 50 else 1,
        fresh=score["freshness"], priced=score["price"], offer=score["offer"],
        penalty=" · штраф за общий телефон −%d" % score["penalty"]
        if score["penalty"] else "",
        label=score["label"], points=score["points"],
        address=address,
        floor=fmt_num(item.get("floor_number")) or "—",
        floors=fmt_num(item.get("floors_count")) or "—",
        published=item["published_msk"] or "дата неизвестна",
        age=_age_text(item["age_hours"]), latency=latency,
        seen=item["seen_ago"],
        qlabel=html.escape(quality["label"]),
        reason=html.escape(quality["reason"]),
        call=call,
        check='<button type="button" class="objcheck">Проверить объект</button>',
        source={"cian": "ЦИАН", "yandex": "Яндекс"}.get(item.get("source"), "площадке"),
        cut=cut,
        desc='<p class="desc">%s</p>' % description if description else "")


def _age_text(hours):
    if hours is None:
        return "возраст неизвестен"
    if hours < 1:
        return "только что"
    if hours < 48:
        return "%d ч назад" % round(hours)
    return "%d сут назад" % round(hours / 24.0)


# --- «Проверить объект»: публичная карточка Росреестра (блок 4.3 и 4.5) --------
# Данные — rosreestr.check: кадастровый номер, площадь, стоимость, статус
# учёта. Чего в бесплатных данных нет — сказано прямо, в каждой карточке.

EGRN_NOTE = ("Обременения и аресты — только в выписке ЕГРН (госпошлина; заказывает "
             "собственник или риэлтор). ФИО собственника — из ЕГРН и только с "
             "согласия человека. «Экспресс-проверка Домклик» — сторонний сервис "
             "со входом по телефону, здесь не выполняется.")


def _object_rows(result):
    """[(подпись, значение)] — квартира, затем дом; только то, что пришло."""
    rows = []
    premise, building = result.get("premise") or {}, result.get("building") or {}
    if premise:
        rows.append(("Квартира, кадастровый №", premise["cadnum"]))
        if premise["area"] is not None:
            rows.append(("Площадь по ЕГРН", fmt_num(premise["area"]) + " м²"))
        if premise["floor"]:
            rows.append(("Этаж по ЕГРН", premise["floor"]))
        if premise["status"]:
            rows.append(("Статус учёта", premise["status"]))
        if premise["ownership_type"]:
            rows.append(("Форма собственности", premise["ownership_type"]))
        if premise["cost_value"] is not None:
            extra = ""
            if premise["cost_index"]:
                extra = " (%s ₽/м²)" % fmt_price(premise["cost_index"])[:-2]
            rows.append(("Кадастровая стоимость", fmt_price(premise["cost_value"]) + extra))
        if premise["registration_date"]:
            rows.append(("Поставлен на учёт", premise["registration_date"]))
        if premise["cancel_date"]:
            rows.append(("Аннулирован", premise["cancel_date"]))
    if building:
        rows.append(("Дом, кадастровый №", building["cadnum"]))
        details = [part for part in (
            ("%s эт." % building["floors"]) if building["floors"] else "",
            ("%s г." % building["year"]) if building["year"] else "",
            building["materials"], building["purpose"]) if part]
        if details:
            rows.append(("Дом", ", ".join(details)))
        if building["cost_value"] is not None:
            rows.append(("Кадастровая стоимость дома", fmt_price(building["cost_value"])))
    return rows


def _object_flags(result):
    """Флаги сверки с объявлением: площадь (4.3) и этаж."""
    parts = []
    area = result.get("area") or {}
    if area.get("status") == "match":
        parts.append('<p class="ok">Площадь по ЕГРН совпадает с объявлением — %s м²</p>'
                     % fmt_num(area["declared"]))
    elif area.get("status") == "mismatch":
        parts.append('<p class="flag">Несовпадение площади: в объявлении %s м², по ЕГРН '
                     '%s м² (%+.1f м²) — уточнить у собственника: возможна перепланировка '
                     'или в объявлении другая квартира</p>'
                     % (fmt_num(area["declared"]), fmt_num(area["cadastral"]), area["diff"]))
    floor = result.get("floor") or {}
    if floor.get("status") == "mismatch":
        parts.append('<p class="flag">Этаж не совпадает: в объявлении %s, по ЕГРН %s — '
                     'проверьте, та ли это квартира</p>'
                     % (fmt_num(floor["declared"]), fmt_num(floor["actual"])))
    return "".join(parts)


def object_card_html(result):
    """Панель «Росреестр» под лотом: данные, флаги, честная строка о выписке."""
    rows = _object_rows(result)
    note = ('<p class="muted">%s</p>' % html.escape(result["note"])) \
        if result.get("note") else ""
    if rows:
        definition = "".join("<dt>%s</dt><dd>%s</dd>" % (html.escape(label),
                                                         html.escape(value))
                             for label, value in rows)
        body = _object_flags(result) + "<dl>" + definition + "</dl>" + note
    elif result.get("candidates"):
        items = "".join("<li>%s</li>" % html.escape(str(item.get("cadnum") or ""))
                        for item in result["candidates"][:5])
        body = ('<p>Кадастровые номера по этому адресу (поиск Росреестра):</p>'
                '<ul>%s</ul>%s' % (items, note))
    else:
        body = '<p class="flag">%s</p>' % html.escape(
            result.get("note") or "Росреестр не нашёл объект по этому адресу")
    return ('<div class="object"><p class="object-title">Росреестр · публичные данные · '
            '%s МСК</p>%s<p class="muted egrn">%s</p></div>'
            % (html.escape(msk(result.get("checked_at"))), body, html.escape(EGRN_NOTE)))


def _summary(feed):
    return ("Показаны {shown} из {total} · вкладка «{label}» · город {city}"
            .format(**feed))


LIVE_STYLE = """
  :root { --bg:#ffffff; --text:#1a1a1a; --muted:#5b6470; --card:#f7f8fa;
    --border:#dfe3e8; --accent:#0b57d0; --call:#067647; --call-text:#ffffff;
    --new:#fff7ccd9; --clean-bg:#e7f6ec; --clean:#067647; --busy-bg:#fee4e2;
    --busy:#b42318; --check-bg:#fff4e5; --check:#8a4b00; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#121212; --text:#e6e6e6; --muted:#9aa4b2; --card:#1c1f24;
      --border:#2c3138; --accent:#7fb0ff; --call:#067647; --call-text:#ffffff;
      --new:#4a3a12; --clean-bg:#10301c; --clean:#69db7c; --busy-bg:#4a1c1a;
      --busy:#ff8a80; --check-bg:#3a2a10; --check:#ffc078; } }
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    max-width: 980px; margin: 0 auto; padding: 1rem; background: var(--bg);
    color: var(--text); font-size: 17px; line-height: 1.45; }
  h1 { font-size: 1.5rem; margin: .4rem 0 .3rem; }
  .sub { color: var(--muted); font-size: .9rem; margin: 0 0 .8rem; }
  a { color: var(--accent); }
  .tabs { display: flex; flex-wrap: wrap; gap: .4rem; margin-bottom: .5rem; }
  .tabs a { padding: .45rem .8rem; border-radius: 999px; border: 1px solid
    var(--border); text-decoration: none; color: var(--text); font-weight: 600; }
  .tabs a.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .tabs .count { opacity: .8; font-weight: 400; margin-left: .3rem; }
  .hint { color: var(--muted); font-size: .85rem; margin: 0 0 .6rem; }
  .bar { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;
    margin-bottom: .8rem; font-size: .9rem; color: var(--muted); }
  button { font-size: .95rem; padding: .4rem .7rem; border-radius: 8px;
    border: 1px solid var(--border); background: var(--bg); color: var(--text);
    cursor: pointer; }
  .lot { background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: .8rem 1rem; margin-bottom: .8rem; }
  .lot.unread { border-color: var(--accent); box-shadow: inset 4px 0 0 var(--accent);
    background: var(--new); }
  .lot.flash { animation: flash 2s ease-out 1; }
  @keyframes flash { from { outline: 3px solid var(--accent); }
    to { outline: 3px solid transparent; } }
  .top { display: flex; flex-wrap: wrap; gap: .3rem .8rem; align-items: baseline; }
  .price { font-size: 1.45rem; font-weight: 700; color: var(--accent); }
  .rooms { font-weight: 600; }
  .addr { font-weight: 600; margin: .25rem 0 .1rem; }
  .muted { color: var(--muted); font-weight: 400; }
  .score { margin-left: auto; padding: .05rem .55rem; border-radius: 999px;
    font-size: .8rem; font-weight: 600; border: 1px solid var(--border); }
  .score.s3 { background: var(--new); border-color: transparent; }
  .score.s2 { opacity: .95; }
  .score.s1 { color: var(--muted); }
  .quality { margin: .35rem 0; font-weight: 600; }
  .quality.clean { color: var(--clean); }
  .quality.busy { color: var(--busy); }
  .quality.check { color: var(--check); }
  .actions { display: flex; flex-wrap: wrap; gap: .6rem; align-items: center;
    margin: .45rem 0 .1rem; }
  .call { display: inline-block; background: var(--call); color: var(--call-text);
    font-size: 1.25rem; font-weight: 700; padding: .65rem 1.6rem;
    border-radius: 12px; text-decoration: none; }
  .nophone { color: var(--muted); }
  .open { font-size: .95rem; }
  .cut { color: #b42318; font-weight: 600; }
  .desc { margin: .4rem 0 0; color: var(--muted); display: -webkit-box;
    -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .empty { background: var(--card); border: 1px dashed var(--border);
    border-radius: 12px; padding: 1.2rem 1rem; color: var(--muted); }
  .empty b { color: var(--text); }
  .error { color: var(--busy); font-weight: 600; }
  .objcheck { font-size: .9rem; padding: .35rem .7rem; }
  .object-slot { margin-top: .45rem; }
  .object { background: var(--bg); border: 1px dashed var(--border);
    border-radius: 10px; padding: .55rem .8rem .6rem; font-size: .93rem; }
  .object-title { margin: 0 0 .25rem; font-weight: 600; }
  .object dl { margin: .2rem 0 0; display: grid; grid-template-columns: max-content 1fr;
    gap: .12rem .9rem; }
  .object dt { color: var(--muted); }
  .object dd { margin: 0; }
  .object ul { margin: .2rem 0; padding-left: 1.2rem; }
  .object .ok { color: var(--clean); font-weight: 600; margin: 0 0 .25rem; }
  .object .flag { color: var(--busy); font-weight: 600; margin: 0 0 .25rem; }
  .object .egrn { margin: .45rem 0 0; font-size: .85rem; }
  .object-form { display: flex; flex-wrap: wrap; gap: .45rem; align-items: center;
    font-size: .95rem; }
  .object-form input { width: 8rem; }
  input { font-size: 1rem; padding: .45rem .6rem; border-radius: 8px;
    border: 1px solid var(--border); }
  form.inline { display: flex; gap: .5rem; margin: 1rem 0; }
"""

LIVE_SCRIPT = """
(function () {
  var feed = @FEED@;
  var key = 'live_seen:' + feed.city;
  var base = document.title;
  var list = document.getElementById('list');
  var status = document.getElementById('poll');
  var seen = {};
  try { JSON.parse(localStorage.getItem(key) || '[]').forEach(function (u) { seen[u] = 1; }); } catch (e) {}
  var urls = {}; feed.items.forEach(function (item) { urls[item.url] = 1; });
  var started = false;
  // «Проверить объект»: карточка Росреестра по адресу лота. Номер квартиры
  // вводит риэлтор — в адресе объявления его нет. Ответ рендерит сервер
  // (/api/object-check); готовые карточки переживают перерисовку ленты.
  var checks = {};   // url -> готовая карточка
  var flats = {};    // url -> последний введённый номер квартиры
  // непрочитанные — только в «Новых»: в архив и вторую волну лоты приходят
  // с возрастом, а не как новость
  var track = feed.tab === 'new';

  function save() {
    try { localStorage.setItem(key, JSON.stringify(Object.keys(seen).slice(-3000))); } catch (e) {}
  }
  function unread() {
    return feed.items.filter(function (item) { return !seen[item.url]; });
  }
  function paint() {
    Array.prototype.forEach.call(list.querySelectorAll('.lot'), function (node) {
      node.classList.toggle('unread', track && !seen[node.dataset.url]);
    });
    var left = unread().length;
    document.getElementById('mark').style.visibility = track && left ? 'visible' : 'hidden';
    document.title = track && left ? '(' + left + ') ' + base : base;
    feed.tabs.forEach(function (tab) {
      var node = document.querySelector('[data-tab="' + tab.id + '"] .count');
      if (node) { node.textContent = tab.count; }
    });
    document.getElementById('summary').textContent =
      'Показаны ' + feed.shown + ' из ' + feed.total + ' · обновлено ' + feed.generated_msk + ' МСК';
  }
  function mark(url) {
    if (seen[url]) { return; }
    seen[url] = 1; save(); paint();
  }
  function notify(items) {
    if (!track || localStorage.getItem('live_notify') !== '1' ||
        !('Notification' in window) || Notification.permission !== 'granted') { return; }
    items.slice(0, 3).forEach(function (item) {
      try { new Notification('Новый собственник', { body: item.summary, tag: item.url }); } catch (e) {}
    });
  }
  function apply(next, fresh) {
    var added = next.items.filter(function (item) { return !urls[item.url]; });
    feed = next;
    urls = {}; feed.items.forEach(function (item) { urls[item.url] = 1; });
    if (fresh || added.length) {
      list.innerHTML = feed.cards_html ||
        '<div class="empty">' + emptyText(feed.tab) + '</div>';
      added.forEach(function (item) {
        var node = list.querySelector('[data-url="' + item.url + '"]');
        if (node) { node.classList.add('flash'); }
      });
      notify(added);
      restoreChecks();
    }
    paint();
  }
  function restoreChecks() {
    Array.prototype.forEach.call(list.querySelectorAll('.lot'), function (node) {
      var slot = node.querySelector('.object-slot');
      if (slot && checks[node.dataset.url]) { slot.innerHTML = checks[node.dataset.url]; }
    });
  }
  function objectFail(slot, message) {
    slot.innerHTML = '';
    var line = document.createElement('p');
    line.className = 'flag';
    line.textContent = 'не получилось: ' + message;
    slot.appendChild(line);
  }
  function emptyText(tab) {
    if (tab === 'new') { return '<b>Новых собственников нет.</b> Лента обновится сама, ' +
      'как только конвейер занесёт лот — обычно в пределах 10–15 минут после публикации.'; }
    return 'В этой вкладке лотов нет.';
  }
  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }
  async function tick() {
    var since = started ? feed.version : -1;
    started = true;
    try {
      var response = await fetch('/api/live?tab=' + encodeURIComponent(feed.tab) +
        '&city=' + encodeURIComponent(feed.city) + '&since=' + since,
        { cache: 'no-store' });
      if (response.status === 401) { window.location.reload(); return 15000; }
      if (!response.ok) { throw new Error('HTTP ' + response.status); }
      var next = await response.json();
      status.textContent = ''; status.className = '';
      if (next.version !== feed.version || since < 0) { apply(next, since < 0); }
      return 1000;
    } catch (error) {
      status.textContent = 'связь с сервером прервалась — пробую снова (' + error.message + ')';
      status.className = 'error';
      return 10000;
    }
  }
  async function loop() {
    var forced = 0;
    // без новых строк лоты всё равно стареют и переходят между вкладками —
    // раз в пять минут переспрашиваем целиком
    while (true) {
      if (Date.now() - forced > 300000) { started = false; forced = Date.now(); }
      var wait = await tick();
      await sleep(wait);
    }
  }
  document.getElementById('mark').addEventListener('click', function () {
    feed.items.forEach(function (item) { seen[item.url] = 1; });
    save(); paint();
  });
  var bell = document.getElementById('bell');
  function bellText() {
    var on = localStorage.getItem('live_notify') === '1';
    bell.textContent = on ? 'Уведомления вкладки: включены' : 'Уведомления вкладки: выключены';
  }
  bell.addEventListener('click', async function () {
    if (!('Notification' in window)) { bell.textContent = 'Браузер не показывает уведомления'; return; }
    var permission = await Notification.requestPermission();
    localStorage.setItem('live_notify', permission === 'granted' ? '1' : '0');
    bellText();
  });
  bellText();
  list.addEventListener('click', function (event) {
    var node = event.target.closest('.lot');
    if (node) { mark(node.dataset.url); }
    var button = event.target.closest('.objcheck');
    if (!button || !node) { return; }
    var slot = node.querySelector('.object-slot');
    if (!slot) { return; }
    // повторный клик по кнопке сворачивает панель
    if (slot.innerHTML) { slot.innerHTML = ''; return; }
    slot.innerHTML = '<form class="object-form">квартира № ' +
      '<input name="flat" inputmode="numeric" maxlength="5" placeholder="из объявления" autocomplete="off">' +
      '<button type="submit">Проверить</button>' +
      '<span class="muted">пусто — проверить только дом</span></form>';
    var input = slot.querySelector('input');
    input.value = flats[node.dataset.url] || '';
    input.focus();
  });
  list.addEventListener('submit', async function (event) {
    var form = event.target.closest('.object-form');
    if (!form) { return; }
    event.preventDefault();
    var node = form.closest('.lot');
    var url = node.dataset.url;
    var flat = form.querySelector('input').value.trim();
    var slot = node.querySelector('.object-slot');
    flats[url] = flat;
    slot.innerHTML = '<p class="muted">спрашиваю Росреестр…</p>';
    try {
      var response = await fetch('/api/object-check', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        cache: 'no-store',
        body: JSON.stringify({ url: url, flat: flat }) });
      if (response.status === 401) { window.location.reload(); return; }
      var data = await response.json();
      if (!response.ok) { throw new Error(data.error || ('HTTP ' + response.status)); }
      checks[url] = data.html;
      slot.innerHTML = data.html;
    } catch (error) {
      objectFail(slot, error.message);
    }
  });
  paint();
  loop();
})();
"""

LIVE_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Свежие собственники — realtor-service</title>
<style>@STYLE@</style>
</head>
<body>
<h1>Свежие собственники — @CITY@</h1>
<p class="sub">Рабочая лента: обновляется сама, новые лоты — наверху и подсвечены ·
<a href="/status">журнал прогонов</a> · <a href="/">поиск лотов</a></p>
<nav class="tabs">@TABS@</nav>
<p class="hint">@HINT@</p>
<div class="bar"><span id="summary">@SUMMARY@</span>
<button type="button" id="mark">отметить прочитанными</button>
<button type="button" id="bell">Уведомления вкладки</button>
<span id="poll"></span></div>
<div id="list">@CARDS@</div>
<script>@SCRIPT@</script>
</body>
</html>
"""

LIVE_LOGIN = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Свежие собственники — вход — realtor-service</title>
<style>@STYLE@</style>
</head>
<body>
<h1>Свежие собственники</h1>
<p>Лента открыта только по коду доступа — тот же, что в Mini App и в журнале
прогонов: на ней телефоны собственников.</p>
@MESSAGE@
<form class="inline" method="post" action="/live">
  <input type="password" name="code" placeholder="код доступа"
         autocomplete="current-password" autofocus required>
  <button type="submit">Войти</button>
</form>
</body>
</html>
"""

EMPTY = {
    "new": ("<div class=\"empty\"><b>Новых собственников нет.</b> Лента обновится "
            "сама, как только конвейер занесёт лот — обычно в пределах 10–15 "
            "минут после публикации.</div>"),
}
EMPTY_DEFAULT = '<div class="empty">В этой вкладке лотов нет.</div>'


def _fill(template, values):
    """@NAME@ в шаблоне -> значение. Подставленный текст не разбирается."""
    return re.sub(r"@([A-Z_]+)@",
                  lambda match: str(values.get(match.group(1), match.group(0))),
                  template)


def render_login(message=""):
    block = ('<p class="error">%s</p>' % html.escape(message)) if message else ""
    return _fill(LIVE_LOGIN, {"STYLE": LIVE_STYLE, "MESSAGE": block})


def render_page(feed):
    tabs = []
    for tab in feed["tabs"]:
        tabs.append('<a href="/live?tab=%s" data-tab="%s"%s>%s<span class="count">%d</span></a>'
                    % (tab["id"], tab["id"],
                       ' class="active"' if tab["id"] == feed["tab"] else "",
                       html.escape(tab["label"]), tab["count"]))
    cards = feed["cards_html"] or EMPTY.get(
        feed["tab"], EMPTY_DEFAULT)
    script = json.dumps(feed, ensure_ascii=False).replace("<", "\\u003c")
    return _fill(LIVE_PAGE, {
        "STYLE": LIVE_STYLE, "CITY": html.escape(feed["city"]),
        "TABS": "".join(tabs), "HINT": html.escape(tab_of(feed["tab"])["hint"]),
        "SUMMARY": html.escape(_summary(feed)),
        "CARDS": cards,
        "SCRIPT": _fill(LIVE_SCRIPT, {"FEED": script}),
    })
