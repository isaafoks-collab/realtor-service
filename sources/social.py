# -*- coding: utf-8 -*-
"""Разбор текста соцпоста (Telegram/VK) без API: телефон, цена, адрес, ЖК.

Правило: регэкспы — только подсказки. Всё, что не подтверждено, остаётся
None, а сомнительные срабатывания попадают в diagnostics для отчёта F2.
"""
import json
import os
import re

from contacts import norm_phone

MIN_PRICE = 1_500_000
MAX_PRICE = 500_000_000

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_PATH = os.path.join(ROOT, "owner_rules.json")
DEFAULT_STOP_PHRASES = ("правила группы", "о боте", "о канале")


def _load_stop_phrases():
    """Стоп-фразы из owner_rules.json: social.stop_phrases."""
    try:
        with open(RULES_PATH, encoding="utf-8") as handle:
            rules = json.load(handle)
    except (OSError, ValueError):
        return DEFAULT_STOP_PHRASES
    values = (rules.get("social") or {}).get("stop_phrases")
    if isinstance(values, list) and values:
        return tuple(str(item).strip().lower()
                     for item in values if str(item).strip())
    return DEFAULT_STOP_PHRASES


STOP_PHRASES = _load_stop_phrases()


def stop_phrase(text, phrases=None):
    """Первые 100 символов: если есть стоп-фраза — вернуть её."""
    head = (text or "")[:100].lower()
    for phrase in (phrases or STOP_PHRASES):
        if phrase.lower() in head:
            return phrase
    return None

OWNER_MARKERS = (
    "собственник", "собственница", "собственники", "от хозяина", "хозяин",
    "без комиссии", "без агентов", "без риэлтора", "без риелтора",
    "без посредников", "напрямую от собственника",
)
AGENT_MARKERS = (
    "агент", "агентство", "риэлтор", "риелтор", "комиссия", "подбор",
    "брокер", "менеджер по продаже",
)
RENT_MARKERS = (
    "сдается", "сдаётся", "сдам", "снять", "аренда", "аренду",
    "на длительный срок", "длительно", "залог",
)

PHONE_RE = re.compile(
    r"(?<![\d])(?:\+7|8)[\s\-()]*(?:\d[\s\-()]*){10}(?![\d])")
CADASTRAL_RE = re.compile(r"\b\d{2}:\d{2}:\d{6,7}:\d{1,5}\b")
AREA_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м\.?|м²|м2|квм|кв\.м\.?)", re.I)
ROOMS_RE = re.compile(
    r"(?<![\d])(\d)\s*[- ]?\s*(?:комн|комнатн|к\.?\s*кв)", re.I)
STUDIO_RE = re.compile(r"\bстуди[яи]\b", re.I)
PRICE_RE = re.compile(
    r"(?<![\d])(\d{1,3}(?:[ \u00a0]\d{3})+|\d+(?:[.,]\d+)?)"
    r"\s*(млн|млрд|тыс(?:\.|яч)?)?\s*\.?\s*"
    r"(?:₽|руб(?:\.|лей)?|р\.?)(?!\w)", re.I)
ADDRESS_MARKERS = (
    "ул.", "улица", "пр-т", "проспект", "шоссе", "пер.", "переулок",
    "бульвар", "наб.", "набережная", "мкр", "микрорайон", "жк",
    "пос.", "посёлок", "поселок", "рп", "с.", "деревня", "д.",
)


def _clean(text):
    text = (text or "").replace("\u00a0", " ").replace("&nbsp;", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _snippet(text, limit=180):
    flat = " ".join((text or "").split())
    return flat[:limit]


def owner_markers(text, markers=None):
    low = (text or "").lower()
    return [marker for marker in (markers or OWNER_MARKERS)
            if marker.lower() in low]


def agent_markers(text, markers=None):
    """Агентские маркеры без ложного срабатывания на отрицания."""
    low = (text or "").lower()
    for phrase in ("без комиссии", "без агентов", "без риэлтора",
                   "без риелтора", "без посредников",
                   "комиссия не взимается", "агентов прошу",
                   "риэлторов прошу", "риелторов прошу"):
        low = low.replace(phrase, " ")
    return [marker for marker in (markers or AGENT_MARKERS)
            if marker.lower() in low]


def _price_value(number, suffix):
    raw = str(number).replace(" ", "").replace("\u00a0", "")
    raw = raw.replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        return None
    suffix = (suffix or "").lower()
    if suffix.startswith("млрд"):
        value *= 1_000_000_000
    elif suffix.startswith("млн"):
        value *= 1_000_000
    elif suffix.startswith("тыс"):
        value *= 1_000
    return value


def extract_prices(text):
    """(лучшая цена, все валидные, отброшенные кандидаты)."""
    valid, rejected = [], []
    for match in PRICE_RE.finditer(text or ""):
        value = _price_value(match.group(1), match.group(2))
        if value is None:
            rejected.append({"value": match.group(0), "reason": "parse"})
        elif not (MIN_PRICE <= value <= MAX_PRICE):
            rejected.append({"value": value, "reason": "out_of_range"})
        else:
            valid.append(value)
    best = max(valid) if valid else None
    return best, valid, rejected


def extract_phone(text):
    valid, rejected = [], []
    for match in PHONE_RE.finditer(text or ""):
        phone = norm_phone(None, match.group(0))
        if phone:
            valid.append(phone)
        else:
            rejected.append({"value": match.group(0), "reason": "phone"})
    return (valid[0] if valid else None), valid, rejected


def extract_area(text):
    match = AREA_RE.search(text or "")
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def extract_rooms(text):
    if STUDIO_RE.search(text or ""):
        return "0"
    match = ROOMS_RE.search(text or "")
    return match.group(1) if match else None


def extract_cadastral(text):
    match = CADASTRAL_RE.search(text or "")
    return match.group(0) if match else None


_LEADING_MARKERS = (
    "ул.", "улица", "пр-т", "проспект", "шоссе", "пер.", "переулок",
    "бульвар", "наб.", "набережная", "мкр", "микрорайон", "жк",
)


def _address_candidate(line):
    """Вырезать адрес из строки, даже если в ней есть цена или телефон."""
    low = line.lower()
    positions = [(low.find(marker), marker) for marker in ADDRESS_MARKERS
                 if marker in low]
    if not positions:
        return None
    position, marker = min(positions)
    candidate = line[position:] if marker in _LEADING_MARKERS else line
    candidate = re.split(
        r",?\s*(?:\+7|8)[\s\-()]*\d[\d\s\-()]{8,}", candidate)[0]
    candidate = re.split(
        r",?\s*\d[\d\s]{3,}\s*(?:руб|₽|млн|тыс)", candidate,
        flags=re.I)[0]
    candidate = re.split(
        r"\b(?:цена|стоимость|тел\.?|телефон)\b", candidate,
        flags=re.I)[0]
    return candidate.strip(" ,.;")


def extract_address(text, city=None):
    """Адрес: сначала строка с адресными маркерами, потом ЖК/улица."""
    lines = [line for line in _clean(text).splitlines() if line]
    candidates = []
    for line in lines:
        candidate = _address_candidate(line)
        if candidate:
            candidates.append(candidate)
    if not candidates:
        match = re.search(
            r"(?:ЖК|жк)\s*[«\"']?[А-Яа-яA-Za-z0-9\-\s]{2,40}", text or "")
        if match:
            candidates.append(match.group(0))
    if not candidates:
        return None
    address = max(candidates, key=len).strip(" ,.;")
    if city and city.lower() not in address.lower():
        address = "%s, %s" % (city, address)
    return address[:300] or None


def extract_fields(text, city=None, owner_markers_list=None,
                   agent_markers_list=None):
    text = _clean(text)
    price, prices, price_rejected = extract_prices(text)
    phone, phones, phone_rejected = extract_phone(text)
    area = extract_area(text)
    rooms = extract_rooms(text)
    address = extract_address(text, city)
    cadastral = extract_cadastral(text)
    owners = owner_markers(text, owner_markers_list)
    agents = agent_markers(text, agent_markers_list)
    rent = [marker for marker in RENT_MARKERS if marker in text.lower()]

    diagnostics = []
    for item in price_rejected:
        diagnostics.append({
            "reason": "price_" + item["reason"],
            "value": str(item["value"]),
            "snippet": _snippet(text),
        })
    for item in phone_rejected:
        diagnostics.append({
            "reason": "phone_" + item["reason"],
            "value": str(item["value"]),
            "snippet": _snippet(text),
        })
    if len(prices) + len(price_rejected) > 1:
        diagnostics.append({
            "reason": "multiple_prices",
            "value": ",".join(str(int(value)) for value in prices),
            "snippet": _snippet(text),
        })
    if owners and agents:
        diagnostics.append({
            "reason": "owner_and_agent_markers",
            "value": ",".join(owners + agents),
            "snippet": _snippet(text),
        })
    if rent and price:
        diagnostics.append({
            "reason": "rent_with_sale_price",
            "value": ",".join(rent),
            "snippet": _snippet(text),
        })
    return {
        "text": text,
        "price": price,
        "prices": prices,
        "phone": phone,
        "phones": phones,
        "area": area,
        "rooms": rooms,
        "address": address,
        "cadastral_number": cadastral,
        "owner_markers": owners,
        "agent_markers": agents,
        "rent_markers": rent,
        "is_owner_hint": 1 if owners else 0,
        "diagnostics": diagnostics,
    }
