# -*- coding: utf-8 -*-
"""Парсер ЦИАН v14: API-мегаполисы + HTML-сбор по каждому городу отдельно."""
import json, os, random, re, time, sys
from collections import OrderedDict
from datetime import datetime, timezone
from httpclient import fetch_with_backoff, pause, session
from cities import cities_to_collect

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                "Content-Type": "application/json"}
API_URL = "https://api.cian.ru/search-offers/v2/search-offers-desktop/"
API_CITIES = [("Москва", 1), ("Санкт-Петербург", 2), ("Екатеринбург", 4777),
              ("Казань", 4659), ("Новосибирск", 4821), ("Краснодар", 4820)]
TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
CIAN_EXCEPT = {"Химки": "khimki", "Немчиновка": "nemchinovka",
               "Старая Купавна": "staraya-kupavna",
               "Ртищево": "rtishchevo", "Мытищи": "mytishchi"}

def cian_slug_for(city):
    if city in CIAN_EXCEPT:
        return CIAN_EXCEPT[city]
    out = ""
    for ch in city.lower():
        if ch == " " or ch == "-":
            out += "-"
        else:
            out += TRANSLIT.get(ch, "")
    return out

def json_query(rid, page, owners_only=False):
    q = {"_type": "flatsale",
         "engine_version": {"type": "term", "value": 2},
         "region": {"type": "terms", "value": [rid]},
         "page": {"type": "term", "value": page}}
    if owners_only:
        q["is_by_homeowner"] = {"type": "term", "value": True}
    return {"jsonQuery": q}

def fetch_api(sess, body, label):
    for attempt in range(3):
        try:
            r = sess.post(API_URL, json=body, timeout=25)
            if r.status_code == 200:
                data = r.json()
                offers = (data.get("data") or {}).get("offersSerialized") or []
                return offers if isinstance(offers, list) else []
            print("[WARN] %s: HTTP %d; попытка %d/3" % (label, r.status_code, attempt + 1))
        except Exception as e:
            print("[WARN] %s: %s; попытка %d/3" % (label, type(e).__name__, attempt + 1))
        time.sleep(10 + attempt * 8 + random.uniform(0, 5))
    return None

def owner_ids_from_html(text):
    matches = list(re.finditer(r"/sale/flat/(\d+)/", text))
    owners = set()
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(text), start + 6000)
        segment = text[start:end]
        if 'data-type="homeowner"' in segment or re.search(r">Собственник<", segment):
            owners.add(match.group(1))
    return owners

def offers_from_html(text):
    """Полные офферы из встроенного состояния страницы поиска ЦИАН.

    ЦИАН кладёт их в window._cianConfig['frontend-serp'] -> initialState
    -> results.offers. Если разметка изменилась — возвращаем [] и caller
    откатывается на старый сбор по regex-идентификаторам.
    """
    marker = "window._cianConfig['frontend-serp']"
    pos = 0
    while True:
        pos = text.find(marker, pos)
        if pos < 0:
            return []
        starts = []
        concat = text.find(".concat(", pos)
        if concat >= 0:
            starts.append(concat + len(".concat("))
        eq = text.find("=", pos)
        if eq >= 0:
            starts.append(eq + 1)
        for start in starts:
            while start < len(text) and text[start] in " \t\r\n":
                start += 1
            try:
                arr, _ = json.JSONDecoder().raw_decode(text[start:])
            except ValueError:
                continue
            if not isinstance(arr, list):
                continue
            for entry in arr:
                if not isinstance(entry, dict) or entry.get("key") != "initialState":
                    continue
                value = entry.get("value")
                results = value.get("results") if isinstance(value, dict) else None
                offers = results.get("offers") if isinstance(results, dict) else None
                if not isinstance(offers, list):
                    continue
                out = []
                for offer in offers:
                    if not isinstance(offer, dict):
                        continue
                    oid = offer.get("id") or offer.get("cianId")
                    if oid:
                        offer["id"] = oid
                        out.append(offer)
                if out:
                    return out
        pos += len(marker)


def fetch_city_html(sess, slug, page, label):
    url = "https://%s.cian.ru/kupit-kvartiru/?p=%d" % (slug, page)
    for attempt in range(2):
        try:
            r = sess.get(url, timeout=25)
            if r.status_code == 200:
                offers = offers_from_html(r.text)
                if offers:
                    owners = owner_ids_from_html(r.text)
                    owners.update(str(o["id"]) for o in offers if o.get("isByHomeowner"))
                    return offers, owners
                ids = re.findall(r"/sale/flat/(\d+)/", r.text)
                if ids:
                    owners = owner_ids_from_html(r.text)
                    items = [{"id": str(i), "raw": {}} for i in OrderedDict.fromkeys(ids)]
                    return items, owners
                print("[ПРОПУСК] %s: страниц нет (%s)" % (label, url))
                return [], set()
            print("[WARN] %s: HTTP %d (%s)" % (label, r.status_code, url))
        except Exception as e:
            print("[WARN] %s: %s (%s)" % (label, type(e).__name__, url))
        time.sleep(10 + attempt * 8)
    return None, set()


def collect_city_html(sess, city, listings, owners, seen, log=print, fetch=None):
    """Слив одного города в общее хранилище: listings/owners/seen.
    Единая логика с main() — без дублей. fetch подменяется в тестах."""
    fetcher = fetch or fetch_city_html
    slug = cian_slug_for(city)
    label = "%s (html)" % city
    items, owner_ids = fetcher(sess, slug, 1, label)
    if items is None:
        log("[ПРОПУСК] %s: поддомен недоступен" % city)
        return
    new = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        lid = str(it.get("id") or "")
        if not lid:
            continue
        payload = it.get("raw")
        if not isinstance(payload, dict) or not payload:
            payload = it
        if lid not in seen:
            seen.add(lid)
            prev = {}
            new += 1
        else:
            prev = listings.get(lid)
            if not isinstance(prev, dict):
                prev = {}
        old_raw = prev.get("raw")
        # Старый ID-only формат: не затираем уже собранный полный raw.
        if (isinstance(payload.get("raw"), dict) and not payload.get("raw")
                and isinstance(old_raw, dict) and old_raw):
            payload = old_raw
        elif isinstance(old_raw, dict) and old_raw:
            merged = dict(old_raw)
            merged.update(payload)
            payload = merged
        prev["city"] = city
        prev["raw"] = payload
        # Момент сбора (как у Яндекса): без него у ЦИАН last_seen был всегда
        # NULL и сортировка подборки по свежести его теряла (TASK.md п. 1).
        prev["last_seen"] = datetime.now(timezone.utc).isoformat()
        listings[lid] = prev
        if lid in owner_ids:
            owners[lid] = city
    log("[OK] %s: найдено=%d, новых=%d, собственников=%d" % (city, len(items), new, len(owner_ids)))

def main():
    print("[INFO] Парсер ЦИАН v14 стартует")
    sess = session()
    sess.headers.update(BASE_HEADERS)
    listings, owners, seen = OrderedDict(), OrderedDict(), set()

    test = len(sys.argv) > 1 and sys.argv[1].startswith("тест")
    per_city = ["Саратов", "Энгельс", "Одинцово"] if test else cities_to_collect()

    # 1) API-мегаполисы: два прохода (все, потом только собственники)
    for owners_only in (False, True):
        for name, rid in API_CITIES:
            for page in (1, 2):
                label = "%s%s стр.%d" % (name, " (собственники)" if owners_only else "", page)
                offers = fetch_api(sess, json_query(rid, page, owners_only), label)
                if offers is None:
                    continue
                for it in offers:
                    if not isinstance(it, dict) or not it.get("id"):
                        continue
                    lid = str(it["id"])
                    if lid not in seen:
                        seen.add(lid)
                        listings[lid] = {"city": name, "raw": it}
                    listings[lid]["last_seen"] = datetime.now(timezone.utc).isoformat()
                    if owners_only:
                        owners[lid] = name
                print("[OK] %s: найдено=%d, накоплено собственников=%d" % (label, len(offers), len(owners)))
                pause(14)

    # 2) HTML-сбор по каждому городу отдельно (1 страница на город)
    for city in per_city:
        collect_city_html(sess, city, listings, owners, seen)
        pause(21)

    print("ИТОГ: объектов=%d, собственников=%d" % (len(listings), len(owners)))
    # слияние с существующим хранилищем: не выбрасывать данные Яндекса и прежние записи
    store_path = os.path.join("data", "listings.json")
    if os.path.exists(store_path):
        try:
            prev = json.load(open(store_path, encoding="utf-8"))
            if "listings" not in prev:
                prev = {"listings": prev}
            kept = 0
            for lid, val in (prev.get("listings") or {}).items():
                if lid not in listings:
                    listings[lid] = val
                    kept += 1
            for oid in prev.get("owners") or []:
                if oid not in owners and oid in listings:
                    owners[oid] = (listings[oid].get("city") or "")
            print("[OK] слияние: сохранено прежних записей=%d" % kept)
        except Exception as e:
            print("[WARN] слияние не удалось: %s" % e)
    os.makedirs("data", exist_ok=True)
    with open(os.path.join("data", "listings.json"), "w", encoding="utf-8") as f:
        json.dump({"listings": listings, "owners": list(owners.keys())}, f, ensure_ascii=False, indent=1)
    print("Сохранено: " + os.path.abspath(os.path.join("data", "listings.json")))

if __name__ == "__main__":
    main()
