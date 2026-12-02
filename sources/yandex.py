# -*- coding: utf-8 -*-
"""Адаптер Яндекс.Недвижимости: обёртка вокруг parser_yandex."""
import parser_yandex
from sources.base import RawListing, SourceError


def _int01(value):
    if value is True:
        return 1
    if value is False:
        return 0
    if isinstance(value, int) and value in (0, 1):
        return value
    return None


def to_raw(rec, city):
    rec = rec if isinstance(rec, dict) else {}
    raw = rec.get("raw") if isinstance(rec.get("raw"), dict) else {}
    oid = raw.get("offerId") or str(rec.get("id") or "").replace("y_", "")
    if not oid:
        return None
    author_type = raw.get("userType") or rec.get("author_type")
    owner = _int01(rec.get("is_owner"))
    homeowner = None
    if owner == 1:
        homeowner = 1
    elif author_type in ("AGENT", "AGENCY", "DEVELOPER", "PRIVATE_AGENT"):
        homeowner = 0
    address = rec.get("address") or raw.get("geocoderAddress") or raw.get("address")
    photo = rec.get("photo_url") or raw.get("photo_url")
    return RawListing(
        source="yandex",
        source_id=str(oid),
        city=city or rec.get("city"),
        address=address,
        price=rec.get("price") or raw.get("price"),
        rooms=rec.get("rooms") or raw.get("roomsCount"),
        area=rec.get("area") or raw.get("area"),
        phone=rec.get("phone") or raw.get("phone"),
        is_owner_hint=owner or 0,
        description=rec.get("description") or raw.get("description"),
        url=rec.get("url") or "https://realty.yandex.ru/offer/%s/" % oid,
        photos=[photo] if photo else [],
        published_at=rec.get("published") or raw.get("creationDate"),
        raw_json=raw,
        cadastral_number=raw.get("cadastralNumber"),
        agent_risk=rec.get("agent_risk"),
        is_calltracking_enabled=None,
        phone_is_calltracking=None,
        author_type=author_type,
        is_by_homeowner=homeowner,
        meta={"source": "yandex"},
    )


def fetch(city, fetcher=None):
    """fetch(city) -> [RawListing]. fetcher(city) подменяется в тестах."""
    if fetcher is not None:
        recs = fetcher(city)
    else:
        slug = parser_yandex.slug_for(city)
        url = ("https://realty.yandex.ru/%s/kupit/kvartira/"
               "?sort=DATE_DESC" % slug)
        sess = parser_yandex.make_session()
        sess.headers.update({"Accept-Language": "ru-RU,ru;q=0.9"})
        try:
            response = parser_yandex.fetch_with_backoff(
                sess.get, url, timeout=25)
        except Exception as error:  # noqa: BLE001
            raise SourceError("%s: %s" % (type(error).__name__, error))
        if response.status_code != 200:
            raise SourceError("HTTP %d" % response.status_code)
        if parser_yandex.captcha_hit(response):
            raise SourceError("капча Яндекса")
        offers = parser_yandex.parse_state(response.text)
        if not offers:
            raise SourceError("Яндекс: офферы не найдены")
        recs = [parser_yandex.extract(offer, city) for offer in offers]
    result = []
    for rec in recs or []:
        if not rec:
            continue
        raw = to_raw(rec, city)
        if raw:
            result.append(raw)
    return result
