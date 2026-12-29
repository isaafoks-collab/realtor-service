# -*- coding: utf-8 -*-
"""Адаптер ЦИАН: переносит логику parser_cian в fetch(city).

Сеть и разбор HTML/API остаются в parser_cian.py; здесь только
преобразование оффера в общий RawListing.
"""
import os
from datetime import datetime, timezone

import parser_cian
from contacts import canonical_url, contacts_of
from sources.base import RawListing, SourceError


def _as_int01(value):
    if value is True:
        return 1
    if value is False:
        return 0
    if isinstance(value, int) and value in (0, 1):
        return value
    return None


def _iso(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    return text or None


def _price(offer):
    terms = offer.get("bargainTerms")
    if isinstance(terms, dict) and terms.get("price") is not None:
        return terms["price"]
    value = offer.get("price")
    if isinstance(value, dict):
        return value.get("value")
    return value


def to_raw(offer, city, is_owner=False):
    offer = offer if isinstance(offer, dict) else {}
    lid = offer.get("id") or offer.get("cianId")
    if not lid:
        return None
    raw = dict(offer)
    raw.setdefault("id", str(lid))
    phone, calltracking, address, photo = contacts_of({"raw": raw})
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    homeowner = _as_int01(raw.get("isByHomeowner"))
    if homeowner is None and is_owner:
        homeowner = 1
    user_type = raw.get("userType") or user.get("userType")
    author_type = user_type or ("OWNER" if homeowner == 1 else None)
    photos = [photo] if photo else []
    description = raw.get("description")
    # адрес лота — канонический: fullUrl оффера несёт поддомен города и
    # параметр поиска, и лот ложился в базу второй строкой рядом со строкой
    # конвейера (contacts.canonical_url)
    url = canonical_url(raw.get("fullUrl")) or (
        "https://www.cian.ru/sale/flat/%s/" % lid)
    return RawListing(
        source="cian",
        source_id=str(lid),
        city=city,
        address=address,
        price=_price(raw),
        rooms=raw.get("roomsCount"),
        area=raw.get("totalArea"),
        phone=phone,
        is_owner_hint=1 if (homeowner == 1 or is_owner) else 0,
        description=description,
        url=url,
        photos=photos,
        published_at=_iso(raw.get("addedTimestamp") or raw.get("creationDate")),
        raw_json=raw,
        cadastral_number=raw.get("cadastralNumber"),
        is_calltracking_enabled=_as_int01(raw.get("isCalltrackingEnabled")),
        phone_is_calltracking=calltracking,
        author_type=author_type,
        is_by_homeowner=homeowner,
        meta={"source": "cian"},
    )


def fetch(city, fetcher=None):
    """fetch(city) -> [RawListing]. fetcher(city) подменяется в тестах."""
    if fetcher is not None:
        offers = fetcher(city)
        owners = set()
    else:
        # пауза после капчи — общая с конвейером: файл состояния дозатора
        parser_cian.set_api_state_file(os.path.join("data", "cian_api_state.json"))
        sess = parser_cian.session()
        sess.headers.update(parser_cian.BASE_HEADERS)
        owners = set()
        if city in dict(parser_cian.API_CITIES):
            rid = dict(parser_cian.API_CITIES)[city]
            offers = parser_cian.fetch_api(
                sess, parser_cian.json_query(rid, 1), "%s API" % city)
            if offers is None:
                raise SourceError("ЦИАН API не ответил: %s" % city)
        else:
            offers, owners = parser_cian.fetch_city_html(
                sess, parser_cian.cian_slug_for(city), 1,
                "%s (html)" % city)
            if offers is None:
                raise SourceError("ЦИАН HTML не ответил: %s" % city)
    result = []
    for offer in offers or []:
        if not isinstance(offer, dict):
            continue
        raw = offer.get("raw") if isinstance(offer.get("raw"), dict) else offer
        lid = str(raw.get("id") or offer.get("id") or "")
        raw = to_raw(raw, city, is_owner=lid in owners)
        if raw:
            result.append(raw)
    return result
