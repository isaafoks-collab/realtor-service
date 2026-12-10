# -*- coding: utf-8 -*-
"""Обогащение лота: площади, этаж/дом, состояние, флажки по описанию.

Один вход — запись из data/listings.json ({"city":..., "raw": оффер}).
Один выход — словарь под колонки listings + цена и дата первой точки.

Правило: нет поля в источнике — None. Ничего не додумываем.
totalArea и площади в ЦИАН приходят строкой ("18.7"), реже словарём
({"value": "18.7"}) — понимаем оба варианта.
"""
import re
from datetime import datetime, timezone

MATERIAL_RU = {
    "brick": "кирпич",
    "monolith": "монолит",
    "panel": "панель",
    "monolithBrick": "монолит-кирпич",
    "block": "блок",
    "old": "старый фонд",
    "stalin": "сталинка",
}

# Один регэксп на состояние квартиры (п. 7 задания).
CONDITION_RE = re.compile(
    r"требует ремонта|нужна косметика|нужен ремонт|без отделки|"
    r"евроремонт|свежий ремонт|никто не жил",
    re.IGNORECASE,
)

ADVANCE_RE = re.compile(r"внес[её]н\s+аванс|аванс\s+внес[её]н", re.IGNORECASE)
REPAIR_RE = re.compile(
    r"нужна косметика|требует ремонта|нужен ремонт|без отделки", re.IGNORECASE)
STUDIO_RE = re.compile(r"\bстуди[яиюей]\b", re.IGNORECASE)

DESCRIPTION_SHORT_LEN = 300


def to_number(value):
    """Число из int/float/строки/словаря {"value": ...}. Мусор -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        return to_number(value.get("value"))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", ".").replace("\xa0", "")
        text = re.sub(r"[^0-9.\-]", "", text)
        if not text or text in ("-", ".", "-."):
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def to_int(value):
    number = to_number(value)
    return None if number is None else int(round(number))


def clean_text(value, limit=None):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if not text:
        return None
    return text[:limit] if limit else text


def material_ru(value):
    """brick -> кирпич. Неизвестное значение отдаём как есть."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return MATERIAL_RU.get(text, text)


def _dig(node, *keys):
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def raw_of(rec):
    """Достаёт оффер: у ЦИАН это rec["raw"], у Яндекса — тоже rec["raw"]."""
    raw = rec.get("raw")
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("raw")
    if (isinstance(inner, dict) and inner
            and not any(k in raw for k in
                        ("price", "bargainTerms", "building", "description"))):
        return inner
    return raw


def newbuilding_status(raw):
    """Статус дома из raw.newbuilding: сдан / строится + срок сдачи."""
    nb = raw.get("newbuilding")
    if not isinstance(nb, dict):
        return None
    house = nb.get("house") if isinstance(nb.get("house"), dict) else {}
    finish = house.get("finishDate") if isinstance(house.get("finishDate"), dict) else {}
    year = finish.get("year")
    quarter = finish.get("quarter")
    when = None
    if year:
        when = "%s, %s кв." % (year, quarter) if quarter else str(year)
    finished = house.get("isFinished")
    if finished is True:
        return "сдан (%s)" % when if when else "сдан"
    if finished is False:
        return "строится, сдача: %s" % when if when else "строится"
    if when:
        return "сдача: %s" % when
    return None


def condition_notes(description):
    """Упоминания состояния квартиры: 'требует ремонта; евроремонт'."""
    text = clean_text(description)
    if not text:
        return None
    found = []
    for match in CONDITION_RE.finditer(text):
        phrase = match.group(0).lower()
        if phrase not in found:
            found.append(phrase)
    return "; ".join(found) or None


def deal_flags(description, rooms, nb_status):
    """Флажки-бейджи: аванс, ремонт (торг), студия, строящаяся новостройка."""
    text = clean_text(description) or ""
    flags = []
    if ADVANCE_RE.search(text):
        flags.append("внесён аванс")
    if REPAIR_RE.search(text):
        flags.append("нужна косметика/ремонт — потенциал торга")
    rooms_empty = rooms is None or str(rooms).strip() in ("", "0")
    if rooms_empty and STUDIO_RE.search(text):
        flags.append("студия")
    if nb_status and nb_status.startswith("строится"):
        flags.append("новостройка: " + nb_status)
    return "; ".join(flags) or None


def description_short(description, limit=DESCRIPTION_SHORT_LEN):
    return clean_text(description, limit)


def price_of(rec, raw):
    """Цена: rec.price (Яндекс) -> bargainTerms.price (ЦИАН) -> price.value."""
    for value in (rec.get("price"),
                  _dig(raw, "bargainTerms", "price"),
                  raw.get("price"),
                  _dig(raw, "price", "value")):
        number = to_number(value)
        if number is not None and number > 0:
            return number
    return None


def iso_utc(value):
    """ISO-строка -> ISO UTC. Невалидное -> None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def captured_at_of(rec, raw):
    """Дата первой точки: addedTimestamp (epoch) -> added -> creationDate."""
    added = raw.get("addedTimestamp")
    if isinstance(added, (int, float)) and not isinstance(added, bool) and added > 0:
        return datetime.fromtimestamp(added, timezone.utc).isoformat()
    for value in (raw.get("added"),
                  rec.get("published"),
                  raw.get("creationDate")):
        moment = iso_utc(value)
        if moment:
            return moment
    return None


def activated_at_of(raw):
    """Последнее поднятие объявления: у ЦИАН — addedTimestamp (unix-секунды).
    Для нового объявления совпадает с датой создания, для старого — момент,
    когда собственник поднял его снова («вторая волна»)."""
    added = raw.get("addedTimestamp")
    if isinstance(added, (int, float)) and not isinstance(added, bool) and added > 0:
        return datetime.fromtimestamp(int(added), timezone.utc).isoformat()
    return None


def enrich(lid, rec):
    """Все поля обогащения + цена и дата первой точки для price_history."""
    rec = rec or {}
    raw = raw_of(rec)
    building = raw.get("building") if isinstance(raw.get("building"), dict) else {}
    description = raw.get("description") or rec.get("description") or ""

    rooms = rec.get("rooms")
    if rooms is None:
        rooms = raw.get("roomsCount")

    nb_status = newbuilding_status(raw)

    total_area = to_number(raw.get("totalArea"))
    if total_area is None:
        total_area = to_number(rec.get("area"))

    floors_count = to_int(raw.get("floorsCount"))
    if floors_count is None:
        floors_count = to_int(building.get("floorsCount"))
    if floors_count is None:
        floors_count = to_int(rec.get("floors_total"))

    floor_number = to_int(raw.get("floorNumber"))
    if floor_number is None:
        floor_number = to_int(rec.get("floor"))

    owner = raw.get("isByHomeowner")
    if isinstance(owner, bool):
        is_owner = 1 if owner else 0
    elif rec.get("is_owner") in (0, 1):
        is_owner = int(rec["is_owner"])
    else:
        is_owner = None

    calltracking = raw.get("isCalltrackingEnabled")
    calltracking = int(bool(calltracking)) if isinstance(calltracking, bool) else None

    return {
        "total_area": total_area,
        "living_area": to_number(raw.get("livingArea")),
        "kitchen_area": to_number(raw.get("kitchenArea")),
        "floor_number": floor_number,
        "floors_count": floors_count,
        "build_year": to_int(building.get("buildYear")),
        "building_material": material_ru(building.get("materialType")),
        "balconies_count": to_int(raw.get("balconiesCount")),
        "loggias_count": to_int(raw.get("loggiasCount")),
        "ceiling_height": to_number(raw.get("ceilingHeight")),
        "is_by_homeowner": is_owner,
        "is_calltracking_enabled": calltracking,
        "description_short": description_short(description),
        "condition_notes": condition_notes(description),
        "newbuilding_status": nb_status,
        "deal_flags": deal_flags(description, rooms, nb_status),
        "price": price_of(rec, raw),
        "captured_at": captured_at_of(rec, raw),
        "activated_at": activated_at_of(raw),
    }


# Колонки, которые пишет backfill (без price/captured_at — они для истории).
ENRICH_COLUMNS = (
    "total_area", "living_area", "kitchen_area", "floor_number", "floors_count",
    "build_year", "building_material", "balconies_count", "loggias_count",
    "ceiling_height", "is_by_homeowner", "is_calltracking_enabled",
    "description_short", "condition_notes", "newbuilding_status", "deal_flags",
    "activated_at",
)
