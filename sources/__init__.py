# -*- coding: utf-8 -*-
"""Реестр адаптеров F2. Каждый — fetch(city) -> [RawListing]."""
from sources import cian, telegram, vk, yandex

ADAPTERS = {
    "cian": cian.fetch,
    "yandex": yandex.fetch,
    "telegram": telegram.fetch,
    "vk": vk.fetch,
}


def fetch_source(name, city, **kwargs):
    if name not in ADAPTERS:
        raise KeyError("неизвестный источник: %s" % name)
    return ADAPTERS[name](city, **kwargs)
