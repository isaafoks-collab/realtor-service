# -*- coding: utf-8 -*-
"""Связка заявки собственника с лотом (план B, G2).

Две базы: заявки — warm_leads.db, лоты — listings.db. Признак «собственник на
связи» в listings не хранится — он вычисляется по заявкам с телефоном,
привязанным к лоту (linked_leads), так что базы не могут разойтись.

    link_by_ref    ссылка из заявки -> url лота (mark_call.resolve_listing)
    candidates     запасной путь: лоты того же города и комнатности, ближайшие
                   по площади — собственник подтверждает кнопкой
    linked_leads   для Mini App: у каких лотов есть заявка на связи

Показ контакта: verdict=1 — всегда, когда заявка привязана; verdict=-1 —
только когда заявка привязана (решение мастера 02.12.2026, п. 3); verdict=2 —
не показывается: классификатор или человек уже признал лот агентским.
"""
import os
import sqlite3
from urllib.request import pathname2url

import mark_call
import warm_leads

NEAR_AREA_M2 = 1.0          # допуск по площади для кандидатов
CANDIDATE_LIMIT = 5
# Каким лотам разрешён контакт собственника из заявки (см. модуль).
CONTACT_VERDICTS = (1, -1)


def clean_ref(ref):
    """Ссылка без запроса и якоря: «?utm_source=…» мешал находить id лота."""
    text = (ref or "").strip()
    for sep in ("#", "?"):
        text = text.split(sep)[0]
    return text


def link_by_ref(conn, ref):
    """Ссылка или id лота -> url строки listings | None (не найден)."""
    cleaned = clean_ref(ref)
    if not cleaned:
        return None
    try:
        return mark_call.resolve_listing(conn, cleaned)
    except ValueError:
        # id подходит нескольким лотам — не угадываем, собственник выберет сам
        return None


def candidates(conn, city, rooms, area, limit=CANDIDATE_LIMIT):
    """Лоты-кандидаты для заявки: тот же город (без учёта регистра), та же
    комнатность (если указана 1–3), verdict 1 или -1, с ценой. Первыми —
    в пределах ±NEAR_AREA_M2 от площади заявки, затем ближайшие по площади.
    -> [{url, city, rooms, area, price, address, verdict}]"""
    city = (city or "").strip()
    if not city:
        return []
    # SQLite умеет сравнивать без регистра только латиницу — город сверяем сами
    names = [name for (name,) in conn.execute(
        "SELECT DISTINCT city FROM listings "
        "WHERE city IS NOT NULL AND city != ''")
        if str(name).lower() == city.lower()]
    if not names:
        return []
    where = ["verdict IN (1, -1)", "price IS NOT NULL",
             "city IN (%s)" % ",".join("?" * len(names))]
    params = list(names)
    if rooms in ("1", "2", "3"):
        where.append("CAST(rooms AS INTEGER) = ?")
        params.append(int(rooms))
    target = None
    try:
        target = float(area) if area is not None else None
    except (TypeError, ValueError):
        target = None
    if target is not None:
        where.append("COALESCE(total_area, area) IS NOT NULL")
    order = "ABS(COALESCE(total_area, area) - ?), price" if target is not None \
        else "price"
    if target is not None:
        params.append(target)
    params.append(limit * 4)
    rows = conn.execute(
        "SELECT url, city, rooms, COALESCE(total_area, area) AS area, price, "
        "address, verdict FROM listings WHERE " + " AND ".join(where) +
        " ORDER BY " + order + " LIMIT ?", params).fetchall()
    lots = [{"url": row[0], "city": row[1], "rooms": row[2], "area": row[3],
             "price": row[4], "address": row[5], "verdict": row[6]}
            for row in rows]
    if target is None:
        return lots[:limit]
    near = [lot for lot in lots
            if lot["area"] is not None and abs(lot["area"] - target) <= NEAR_AREA_M2]
    near_urls = {lot["url"] for lot in near}
    rest = [lot for lot in lots if lot["url"] not in near_urls]
    return (near + rest)[:limit]


def _leads_conn(leads_db_path):
    """База заявок открывается только на чтение: веб-процесс не пишет в неё
    и не создаёт журнал транзакций."""
    uri = "file:%s?mode=ro" % pathname2url(os.path.abspath(leads_db_path))
    return sqlite3.connect(uri, uri=True, timeout=10)


def linked_leads(leads_db_path):
    """{url лота: {lead_id, phone, status}} — лоты с заявкой на связи: телефон
    есть, статус не выключен (не «агент»). Из нескольких заявок приоритет у
    новой. Базы заявок нет или она старой схемы — пусто."""
    if not leads_db_path or not os.path.exists(leads_db_path):
        return {}
    offs = ",".join("?" * len(warm_leads.OFF_STATUSES))
    try:
        conn = _leads_conn(leads_db_path)
        try:
            rows = conn.execute(
                "SELECT listing_id, id, contact_phone, status FROM leads "
                "WHERE listing_id IS NOT NULL AND contact_phone IS NOT NULL "
                "AND status NOT IN (%s) ORDER BY id DESC" % offs,
                list(warm_leads.OFF_STATUSES)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    out = {}
    for url, lead_id, phone, status in rows:
        out.setdefault(url, {"lead_id": lead_id, "phone": phone,
                             "status": status})
    return out


def on_connection(leads_db_path, urls):
    """То же для заданных лотов: {url: {lead_id, phone, status}}."""
    wanted = set(urls)
    return {url: info for url, info in linked_leads(leads_db_path).items()
            if url in wanted}


def contact_allowed(verdict, lead):
    """Показывать ли контакт заявки на лоте (решение мастера по verdict)."""
    return bool(lead) and verdict in CONTACT_VERDICTS
