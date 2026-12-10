# -*- coding: utf-8 -*-
"""Контакты лота: телефон, признак коллтрекинга, адрес, фото.

Правило: берём только то, что реально есть в оффере/карточке.
Нет поля — None. Из описания адрес и телефон не выдумываем.
"""
import re
from urllib.parse import urlsplit

MAX_ADDRESS = 300
MAX_PHOTO = 500
# Путь объявления на cian.ru: /<сделка>/<тип объекта>/<id>/
CIAN_PATH_RE = re.compile(r"^(/[a-z]+/[a-z0-9]+/\d+)/?$")
CIAN_SITE = "https://www.cian.ru"


def canonical_url(url):
    """Ключ лота в базе — один адрес на объявление.

    У объявления ЦИАН много адресов: поддомен города (odintsovo.cian.ru,
    m.cian.ru) и параметры поиска (?context=…, ?mlSearchSessionGuid=…).
    Адаптеры Фазы 2 брали такой адрес из fullUrl оффера, а конвейер пишет
    https://www.cian.ru/sale/flat/<id>/ — одно объявление лежало в базе
    двумя строками (10.12.2026). Любой адрес объявления на cian.ru даёт
    один ключ: главный домен и путь без параметров. Прочие адреса (Яндекс,
    посты в соцсетях, где параметры — часть адреса) не меняются, кроме
    прежнего правила про mlSearchSessionGuid. Пустой адрес — ''.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        host = ""
    if host == "cian.ru" or host.endswith(".cian.ru"):
        match = CIAN_PATH_RE.match(parts.path)
        if match:
            return CIAN_SITE + match.group(1) + "/"
    if "mlSearchSessionGuid" in text:
        return text.split("mlSearchSessionGuid")[0].rstrip("?&")
    return text


def clean_text(value, limit):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if not text:
        return None
    return text[:limit]


def norm_phone(country, number):
    """10/11-значный номер -> +7XXXXXXXXXX. Шифротекст и мусор -> None."""
    raw = str(number or "").strip()
    if not raw or re.search(r"[A-Za-zА-Яа-я]", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    cc = re.sub(r"\D", "", str(country or ""))
    if not digits:
        return None
    if cc.startswith("8"):
        cc = "7" + cc[1:]
    if len(digits) == 10:
        if cc and cc != "7":
            return "+" + cc + digits
        return "+7" + digits
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if 10 <= len(digits) <= 15:
        return "+" + digits
    return None


def _first_phone(items):
    for item in items or []:
        if isinstance(item, dict):
            phone = norm_phone(item.get("countryCode"), item.get("number"))
        else:
            phone = norm_phone(None, item)
        if phone:
            return phone
    return None


def phones_of(rec, raw):
    """Первый валидный телефон: phones[] -> user.phoneNumbers[] -> phone."""
    phone = _first_phone(raw.get("phones"))
    if phone:
        return phone
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    phone = _first_phone(user.get("phoneNumbers"))
    if phone:
        return phone
    for value in (rec.get("phone"), raw.get("phone")):
        phone = norm_phone(None, value)
        if phone:
            return phone
    return None


def calltracking_of(raw, phone):
    """1/0 из isCalltrackingEnabled, если телефон вообще есть; иначе None."""
    if not phone:
        return None
    value = raw.get("isCalltrackingEnabled")
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    return None


def address_of(rec, raw):
    """Адрес из структурных полей. При скрытом точном адресе — только userInput."""
    geo = raw.get("geo") if isinstance(raw.get("geo"), dict) else {}
    hidden = bool(raw.get("isNeedHideExactAddress"))
    candidates = [geo.get("userInput")]
    if not hidden:
        location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
        candidates += [
            geo.get("buildingAddress"),
            raw.get("geocoderAddress"),
            location.get("geocoderAddress"),
            location.get("address"),
            raw.get("address"),
        ]
    candidates.append(rec.get("address"))
    for value in candidates:
        text = clean_text(value, MAX_ADDRESS)
        if text:
            return text
    return None


def _norm_photo(url):
    text = clean_text(url, MAX_PHOTO)
    if not text:
        return None
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("http://") or text.startswith("https://"):
        return text
    return None


def photo_of(rec, raw):
    """Главное фото: photos[isDefault] -> photos[0] -> mainImages/fullImages."""
    for value in (rec.get("photo_url"), raw.get("photo_url")):
        photo = _norm_photo(value)
        if photo:
            return photo
    photos = raw.get("photos")
    if isinstance(photos, list) and photos:
        chosen = None
        for item in photos:
            if isinstance(item, dict) and item.get("isDefault"):
                chosen = item
                break
        if chosen is None:
            chosen = photos[0]
        if isinstance(chosen, dict):
            for key in ("fullUrl", "thumbnailUrl", "miniUrl"):
                photo = _norm_photo(chosen.get(key))
                if photo:
                    return photo
        elif isinstance(chosen, str):
            photo = _norm_photo(chosen)
            if photo:
                return photo
    for key in ("mainImages", "fullImages", "origImages", "appLargeImages"):
        values = raw.get(key)
        if isinstance(values, list):
            for value in values:
                photo = _norm_photo(value)
                if photo:
                    return photo
    return None


def _unwrap_raw(rec):
    raw = rec.get("raw")
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("raw")
    if isinstance(inner, dict) and inner:
        markers = ("phones", "photos", "geo", "price", "bargainTerms",
                   "isCalltrackingEnabled")
        if not any(key in raw for key in markers):
            return inner
    return raw


def contacts_of(rec):
    """(phone, phone_is_calltracking, address, photo_url) для записи в БД."""
    rec = rec or {}
    raw = _unwrap_raw(rec)
    phone = phones_of(rec, raw)
    return (
        phone,
        calltracking_of(raw, phone),
        address_of(rec, raw),
        photo_of(rec, raw),
    )


def listing_url(lid, rec):
    """Адрес лота в базе: из записи — в каноническом виде (canonical_url),
    иначе адрес объявления ЦИАН по id."""
    rec = rec or {}
    return canonical_url(rec.get("url")) or (
        "https://www.cian.ru/sale/flat/%s/" % lid)
