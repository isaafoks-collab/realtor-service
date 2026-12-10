# -*- coding: utf-8 -*-
"""Идентификаторы регионов ЦИАН по городам сбора -> cian_regions.json.

API search-offers-desktop принимает регион числом (jsonQuery.region.value),
у каждого города он свой: Одинцово — 175578, Москва — 1. ЦИАН кладёт на
любую свою страницу гео-словарь всех регионов и городов
({"id":175578,"name":"Одинцово","fullName":"Одинцово г.","parentId":4593,...})
— город ищется в нём по имени внутри своей области, а найденное число
проверяется запросом к API (хлебные крошки должны называть этот город).
Поддомены для этого не годятся: у половины городов их нет, и ЦИАН молча
перенаправляет на Москву (тот так и попадал в базу под чужим именем).

Города без своего региона в файл не попадают и не собираются.

Хлебных крошек для проверки мало: id Асбеста ЦИАН объявляет «Недвижимость в
Екатеринбурге», и три мегаполиса собирались по id соседних городов
(10.12.2026). Регион считается подтверждённым, когда адреса офферов называют
нужный город и ни один — другой город-хаб.

    python cian_regions.py            # дообнаружить недостающие и записать
    python cian_regions.py --check    # только показать, каких городов нет
    python cian_regions.py --verify   # проверить все регионы адресами офферов
"""
import collections
import json
import os
import re
import sys

from cities import MOSCOW_OBLAST, SARATOV_OBLAST
from httpclient import fetch_with_backoff, pause, session
import geo
from parser_cian import API_URL, BASE_HEADERS, json_query, offers_of
import jsonstore

ROOT = os.path.dirname(os.path.abspath(__file__))
FILENAME = "cian_regions.json"
GEO_PAGE = "https://www.cian.ru/kupit-kvartiru/"
# {"id":175578,"name":"Одинцово","displayName":"Одинцово","fullName":"Одинцово г.","parentId":4593,...}
GEO_RE = re.compile(
    r'\{"id":(\d+),"name":"[^"]+","displayName":"[^"]+","fullName":'
    r'"[^"]*","parentId":(?:\d+|null)[^{}]*\}')
MOSCOW_OBLAST_ID = 4593
SARATOV_OBLAST_ID = 4609
# ЦИАН называет поиск по городскому округу, а не по его центру
RENAMED = {"Видное": "Ленинском", "Ногинск": "Богородском"}
# id из гео-словаря ЦИАН; проверены адресами офферов (--verify, 10.12.2026)
KNOWN = {"Москва": 1, "Санкт-Петербург": 2, "Екатеринбург": 4743, "Казань": 4777,
         "Новосибирск": 4897, "Краснодар": 4820}


def store_path():
    """Путь к файлу регионов — ровно cian_regions.json в каталоге проекта."""
    path = os.path.abspath(os.path.join(ROOT, FILENAME))
    if ".." in path or os.path.basename(path) != FILENAME:
        raise ValueError("файл регионов должен лежать в каталоге проекта")
    return path


def load():
    try:
        with open(store_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def all_cities():
    return list(dict.fromkeys(list(KNOWN) + MOSCOW_OBLAST + SARATOV_OBLAST))


def same(name, city):
    """Имена равны без регистра и разницы е/ё (в словаре ЦИАН «Пугачев»)."""
    def norm(text):
        return str(text or "").strip().lower().replace("ё", "е")
    return norm(name) == norm(city)


def geo_dictionary(text):
    """id -> запись гео-словаря ЦИАН со страницы поиска."""
    out = {}
    for match in GEO_RE.finditer(text):
        try:
            item = json.loads(match.group(0))
        except ValueError:
            continue
        out[int(item["id"])] = item
    return out


def region_for(city, geo):
    """Запись словаря для города или None: нет в словаре, вне своей области
    или имя принадлежит двум разным местам."""
    if city in KNOWN:
        return {"id": KNOWN[city], "name": city, "fullName": city}
    if city in MOSCOW_OBLAST:
        parent = MOSCOW_OBLAST_ID
    elif city in SARATOV_OBLAST:
        parent = SARATOV_OBLAST_ID
    else:
        return None
    hits = [item for item in geo.values()
            if item.get("parentId") == parent
            and (same(item.get("name"), city) or same(item.get("displayName"), city))]
    return hits[0] if len(hits) == 1 else None


def address_names_city(address, city):
    """Адрес называет этот город: «Одинцово» есть в «Россия, Московская
    область, Одинцовский городской округ, …»; для городов — центров округов
    хватает названия округа (RENAMED)."""
    text = geo.name_key(address)
    if all(geo.name_key(part)[:4] in text for part in city.replace("-", " ").split()):
        return True
    renamed = geo.name_key(RENAMED.get(city, ""))
    return bool(renamed) and renamed[:4] in text


def offers_in_city(offers, city):
    """(свои, чужие, самый частый чужой пункт): адреса офферов называют этот
    город либо другой город-хаб."""
    mine = foreign = 0
    places = collections.Counter()
    for offer in offers:
        geo_o = offer.get("geo") if isinstance(offer.get("geo"), dict) else {}
        address = str(geo_o.get("userInput") or geo_o.get("address") or "")
        if address_names_city(address, city):
            mine += 1
        else:
            hub = geo.hub_named(address)
            if hub and geo.name_key(hub) != geo.name_key(city):
                foreign += 1
            places[hub or geo.locality_of(address) or "<адрес скрыт>"] += 1
    top = places.most_common(1)[0][0] if places else ""
    return mine, foreign, top


def confirmed(sess, rid, city):
    """(True/False, почему нет): адреса офферов региона называют этот город.
    Хлебные крошки не решают — id Асбеста ЦИАН объявляет Екатеринбургом.
    Антибот 403/429/439 не считается ответом «нет»: повторяем с паузой, как
    их трактует fetch_with_backoff."""
    resp = None
    for attempt in range(3):
        resp = fetch_with_backoff(sess.post, API_URL,
                                  json=json_query(rid, 1, owners_only=True),
                                  timeout=25)
        if resp.status_code == 200:
            break
        if attempt < 2:
            pause(20)
    if resp.status_code != 200:
        return False, "HTTP %d" % resp.status_code
    data = resp.json().get("data") or {}
    crumbs = data.get("breadcrumbs") or [{}]
    title = crumbs[0].get("title")
    offers = offers_of({"data": data})
    mine, foreign, top = offers_in_city(offers, city)
    if not offers:
        return False, "в ответе нет объявлений (API: «%s»)" % title
    if foreign or mine * 2 < len(offers):
        return False, "объявления лежат в «%s»: свои %d из %d, чужой хаб %d (API: «%s»)" % (
            top, mine, len(offers), foreign, title)
    return True, ""


def verify(regions):
    """Каждый регион — одним запросом: адреса офферов должны называть свой
    город. Код выхода 1 — есть неверный id."""
    sess = session()
    sess.headers.update(BASE_HEADERS)
    sess.headers["Referer"] = "https://www.cian.ru/"
    bad = 0
    for city, rid in regions.items():
        ok, why = confirmed(sess, rid, city)
        print("%s %s: %d%s" % ("[OK]  " if ok else "[НЕТ] ", city, rid,
                               "" if ok else " — " + why))
        bad += not ok
        pause(4.5)
    print("итог: адресами подтверждены %d регионов из %d" % (len(regions) - bad, len(regions)))
    return 1 if bad else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    regions = dict(KNOWN)
    regions.update(load())
    if "--verify" in argv:
        return verify(regions)
    missing = [city for city in all_cities() if city not in regions]
    if "--check" in argv:
        print("регионов известно: %d, без региона: %s" %
              (len(regions), ", ".join(missing) or "—"))
        return 0
    if missing:
        sess = session()
        sess.headers.update(BASE_HEADERS)
        sess.headers["Referer"] = "https://www.cian.ru/"
        resp = sess.get(GEO_PAGE, timeout=25)
        geo = geo_dictionary(resp.text) if resp.status_code == 200 else {}
        print("гео-словарь: %d записей" % len(geo))
        for city in missing:
            item = region_for(city, geo)
            if not item:
                print("[НЕТ] %s: своего региона в ЦИАН нет" % city)
                continue
            ok, why = confirmed(sess, item["id"], city)
            if ok:
                regions[city] = item["id"]
                print("[OK] %s: %d" % (city, item["id"]))
            else:
                print("[НЕТ] %s: id %d не подтверждён (%s)" % (city, item["id"], why))
            pause(3)
    still = [city for city in all_cities() if city not in regions]
    found = {city: regions[city] for city in all_cities() if city in regions}
    jsonstore.dump_atomic(store_path(), found, indent=1)
    print("записано: %d регионов, без региона: %s" %
          (len(found), ", ".join(still) or "—"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
