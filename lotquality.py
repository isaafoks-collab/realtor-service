# -*- coding: utf-8 -*-
"""Индикатор чистоты лота — первая версия (24.12.2026, блок 5.6а).

Каждому лоту ленты /live — статус «чистый / вероятно занят / проверяется»
с краткой причиной. Это общий механизм: детектор агентов (4.4) и история
лота (5.4) будут подавать в него свои сигналы, а не заводить второй.

Что считается уже сейчас, по данным базы:
- метка продавца на площадке (агентство, агент) — «вероятно занят» сразу
  (5.6а, сигнал «а»);
- телефон встречается в других лотах базы (сигнал «б»);
- возраст объявления: старше 24 часов — «вероятно занят (Этажи)» (3.3),
  3–10 суток — вторая волна (3.4): занят, но мог и не сработаться.

Чего в базе пока нет (сигналы «в», «г», «д»: снято раньше 48 часов, телефон
сменился, текст стал агентским) — для них нужна история наблюдений за лотом
(5.4); пока лот старше суток честно стоит «проверяется», а не «чистый».
Сигналы чистоты: свежая публикация, телефон уникален, метка «собственник».
"""
from datetime import datetime, timezone
from functools import lru_cache

import owner_classifier

CLEAN = "clean"
BUSY = "busy"
CHECK = "check"
LABELS = {CLEAN: "чистый", BUSY: "вероятно занят", CHECK: "проверяется"}
ETAZHI_LABEL = "вероятно занят (Этажи)"
STALE_H = 24.0       # после стольких часов лот уходит из основной ленты (3.3)
WAVE_H = 72.0        # с стольких — вторая волна (3.4)
# телефон при стольких лотах — сильный сигнал занятости; 1–2 — «проверяется»
PHONE_BUSY_MIN = 3


def parse_iso(value):
    """ISO-строка базы -> datetime UTC; нет или мусор -> None."""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def age_hours(lot, now=None):
    """Часов с публикации (нет даты — с обнаружения); None — дат нет."""
    moment = parse_iso(lot.get("published_at")) or parse_iso(lot.get("detected_at"))
    if moment is None:
        return None
    current = datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)
    return max(0.0, (current - moment).total_seconds() / 3600.0)


@lru_cache(maxsize=1)
def _agent_types():
    allowed = owner_classifier.load_rules()["hard_agent"].get("author_types", [])
    return frozenset(str(item).strip().upper() for item in allowed)


def author_is_agent(author_type):
    """Метка агентства на площадке — по списку правил классификатора."""
    value = str(author_type or "").strip().upper()
    return bool(value) and value in _agent_types()


def spell_hours(hours):
    if hours < 48:
        return "%d ч" % round(hours)
    return "%d сут" % round(hours / 24.0)


def spell_shared(count):
    """«ещё в 1 объявлении», «ещё в 2 объявлениях», «ещё в 12 объявлениях»."""
    if count % 10 == 1 and count % 100 != 11:
        return "ещё в %d объявлении" % count
    return "ещё в %d объявлениях" % count


def cleanliness(lot, shared=0, now=None):
    """{status, label, reason, signals} по одному лоту.

    lot — строка listings (словарь), shared — сколько ещё лотов в базе с
    тем же телефоном. Порядок: сильные сигналы занятости, потом возраст,
    потом сомнения, и только затем — «чистый».
    """
    signals = []
    if lot.get("is_by_homeowner") == 0 or author_is_agent(lot.get("author_type")):
        signals.append("agent_mark")
        return {"status": BUSY, "label": LABELS[BUSY],
                "reason": "метка агентства на площадке", "signals": signals}
    if shared >= PHONE_BUSY_MIN:
        signals.append("phone_shared")
        return {"status": BUSY, "label": LABELS[BUSY],
                "reason": "телефон встречается %s" % spell_shared(shared),
                "signals": signals}
    hours = age_hours(lot, now)
    if hours is not None and hours > WAVE_H:
        signals.append("second_wave")
        return {"status": CHECK, "label": LABELS[CHECK],
                "reason": "в продаже %s: вероятно занят (Этажи), но мог и не "
                          "сработаться — вторая волна" % spell_hours(hours),
                "signals": signals}
    if hours is not None and hours > STALE_H:
        signals.append("stale")
        return {"status": BUSY, "label": ETAZHI_LABEL,
                "reason": "в продаже больше %d часов — вероятно занят (Этажи)"
                          % int(STALE_H),
                "signals": signals}
    if shared:
        signals.append("phone_shared")
        return {"status": CHECK, "label": LABELS[CHECK],
                "reason": "телефон встречается %s" % spell_shared(shared),
                "signals": signals}
    if not lot.get("phone"):
        signals.append("no_phone")
        return {"status": CHECK, "label": LABELS[CHECK],
                "reason": "телефона нет в объявлении — открыт только адрес лота",
                "signals": signals}
    if hours is None:
        signals.append("no_date")
        return {"status": CHECK, "label": LABELS[CHECK],
                "reason": "дата публикации неизвестна", "signals": signals}
    signals += ["fresh", "phone_unique"]
    if lot.get("is_by_homeowner") == 1 or lot.get("is_owner") == 1:
        signals.append("owner_mark")
    return {"status": CLEAN, "label": LABELS[CLEAN],
            "reason": "свежая публикация (%s), телефон уникален, метка "
                      "«собственник»" % spell_hours(hours),
            "signals": signals}
