# -*- coding: utf-8 -*-
"""Общий интерфейс источников F2: fetch(city) -> [RawListing].

Адаптеры не пишут в базу: они только возвращают нормализованные записи.
Слияние, дедуп и вердикты — в dedup.py.
"""
from dataclasses import asdict, dataclass, field
from typing import Any

from contacts import norm_phone


class SourceBlocked(Exception):
    """Источник недоступен по внешней причине (нет токена, капча, сеть)."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class SourceError(Exception):
    """Источник ответил, но данные не разобраны."""


def _text(value, limit=None):
    if value is None:
        return None
    text = " ".join(str(value).split()).strip()
    if not text:
        return None
    return text[:limit] if limit else text


def _number(value, cast=float):
    if value is None or value == "":
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def _int01(value):
    if value is True:
        return 1
    if value is False:
        return 0
    if isinstance(value, int) and value in (0, 1):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "да"):
            return 1
        if low in ("false", "0", "нет"):
            return 0
    return None


@dataclass
class RawListing:
    source: str
    source_id: str
    city: str | None = None
    address: str | None = None
    price: float | None = None
    rooms: str | None = None
    area: float | None = None
    phone: str | None = None
    is_owner_hint: int | None = None
    description: str | None = None
    url: str | None = None
    photos: list[str] = field(default_factory=list)
    published_at: str | None = None
    raw_json: dict[str, Any] = field(default_factory=dict)
    cadastral_number: str | None = None
    agent_risk: int | None = None
    is_calltracking_enabled: int | None = None
    phone_is_calltracking: int | None = None
    author_type: str | None = None
    is_by_homeowner: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.source = str(self.source or "").strip().lower()
        self.source_id = str(self.source_id or "").strip()
        if not self.source or not self.source_id:
            raise ValueError("RawListing: нужны source и source_id")
        self.city = _text(self.city)
        self.address = _text(self.address, 300)
        self.rooms = _text(self.rooms)
        self.phone = norm_phone(None, self.phone) if self.phone else None
        self.price = _number(self.price)
        self.area = _number(self.area)
        self.cadastral_number = _text(self.cadastral_number)
        self.is_owner_hint = _int01(self.is_owner_hint)
        self.is_by_homeowner = _int01(self.is_by_homeowner)
        self.is_calltracking_enabled = _int01(self.is_calltracking_enabled)
        self.phone_is_calltracking = _int01(self.phone_is_calltracking)
        self.agent_risk = _number(self.agent_risk, int)
        self.photos = [str(item) for item in (self.photos or []) if item]
        self.raw_json = self.raw_json if isinstance(self.raw_json, dict) else {}
        self.meta = self.meta if isinstance(self.meta, dict) else {}

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return cls(**dict(data or {}))

    def as_rec(self):
        """Запись в форме listings.json для классификатора F1."""
        raw = dict(self.raw_json or {})
        if self.source in ("telegram", "vk"):
            raw["_social"] = True
            raw["_social_source"] = self.source
        return {
            "source": self.source,
            "city": self.city,
            "url": self.url,
            "phone": self.phone,
            "phone_is_calltracking": self.phone_is_calltracking,
            "description": self.description,
            "raw": raw,
        }
