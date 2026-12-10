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

    python cian_regions.py            # дообнаружить недостающие и записать
    python cian_regions.py --check    # только показать, каких городов нет
"""
import json
import os
import re
import sys

from cities import MOSCOW_OBLAST, SARATOV_OBLAST
from httpclient import fetch_with_backoff, pause, session
from parser_cian import API_URL, BASE_HEADERS, json_query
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
KNOWN = {"Москва": 1, "Санкт-Петербург": 2, "Екатеринбург": 4777, "Казань": 4659,
         "Новосибирск": 4821, "Краснодар": 4820}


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


def stem(word):
    """Начало слова без регистра и разницы е/ё: «Химках» -> «химк»."""
    return word.strip().lower().replace("ё", "е")[:4]


def title_matches(title, city):
    """Хлебные крошки ЦИАН склоняют названия («в Химках», «в Старой Купавне») —
    сравниваем основы слов. Для городов — центров округов ЦИАН называет округ
    («в Ленинском» для Видного) — это справочник RENAMED."""
    text = str(title or "").lower().replace("ё", "е")
    if all(stem(part) in text for part in city.replace("-", " ").split()):
        return True
    renamed = RENAMED.get(city)
    return bool(renamed) and stem(renamed) in text


def confirmed(sess, rid, city):
    """(True/False, почему нет): API называет регион именем этого города
    («Недвижимость в Химках»). Антибот 403/429/439 не считается ответом
    «нет»: повторяем с паузой, как их трактует fetch_with_backoff."""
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
    if title_matches(title, city):
        return True, ""
    return False, "в API это «%s»" % title


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    regions = dict(KNOWN)
    regions.update(load())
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
