# -*- coding: utf-8 -*-
"""Парсер Яндекс.Недвижимости v2.0: сбор по каждому городу отдельно."""
import json, re, time, random, sys
from datetime import datetime, timezone
from httpclient import fetch_with_backoff, pause, session as make_session
from cities import cities_to_collect
import jsonstore
import geo

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
CAT_MAP = {"OWNER": (True, 0), "AGENT": (False, 2),
           "PRIVATE_AGENT": (False, 1), "DEVELOPER": (False, 0)}
# rgid Москвы в гео-словаре Яндекса (на любой странице — geo.rgidMsk): у
# московского объявления location.populatedRgid равен ему.
MSK_RGID = 587795
# Столько капч подряд — повод закончить обход: с IP дата-центра Яндекс
# пропускает ~2 страницы из ста (23.12.2026: 32 страницы против 1742 капч за
# сутки), и хождение по остальным городам только задерживает цикл.
CAPTCHA_STREAK = 4

MAJOR_SLUGS = {
    "Москва": "moskva", "Санкт-Петербург": "sankt-peterburg",
    "Екатеринбург": "ekaterinburg", "Казань": "kazan",
    "Новосибирск": "novosibirsk", "Краснодар": "krasnodar",
    "Саратов": "saratov", "Энгельс": "engels",
}
TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

def slug_for(city):
    if city in MAJOR_SLUGS:
        return MAJOR_SLUGS[city]
    out = ""
    for ch in city.lower():
        if ch == " " or ch == "-":
            out += "-"
        else:
            out += TRANSLIT.get(ch, "")
    return out

def parse_root(html):
    """Корень window.INITIAL_STATE страницы каталога — гео страницы и
    офферы; None, если состояния на странице нет."""
    pos = html.find("window.INITIAL_STATE = ")
    if pos < 0:
        pos = html.find("window.INITIAL_STATE=")
    if pos < 0:
        return None
    start = html.find("=", pos) + 1
    while html[start] in " \t":
        start += 1
    obj, _ = json.JSONDecoder().raw_decode(html[start:])
    return obj

def offers_of(root):
    """Офферы из состояния страницы."""
    found = []
    def walk(node, depth=0):
        if depth > 14 or len(found) >= 300:
            return
        if isinstance(node, dict):
            if "offerId" in node and isinstance(node.get("offerId"), str) and len(node) > 8:
                found.append(node)
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node:
                walk(v, depth + 1)
    walk(root)
    return found

def parse_state(html):
    root = parse_root(html)
    return offers_of(root) if root is not None else None

def dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d

def first_photo(o):
    """Первое фото из каталога Яндекса: mainImages -> fullImages -> origImages."""
    for key in ("mainImages", "fullImages", "origImages", "appLargeImages"):
        values = o.get(key)
        if isinstance(values, list):
            for value in values:
                if isinstance(value, str) and value.strip():
                    url = value.strip()
                    return "https:" + url if url.startswith("//") else url
    return None

def extract(o, city):
    oid = o.get("offerId")
    if not oid:
        return None
    price = dig(o, "price", "value")
    area = dig(o, "area", "value")
    rooms = o.get("roomsTotal")
    if isinstance(rooms, str):
        rooms = rooms.strip()
        if rooms.isdigit():
            rooms = int(rooms)
        elif "туди" in rooms.lower():
            rooms = 0
        else:
            rooms = None
    fo = o.get("floorsOffered")
    floor = fo[0] if isinstance(fo, list) and fo else None
    if isinstance(floor, str) and floor.isdigit():
        floor = int(floor)
    ftot = o.get("floorsTotal")
    addr = dig(o, "location", "address") or dig(o, "location", "street")
    geocoder_addr = dig(o, "location", "geocoderAddress")
    photo_url = first_photo(o)
    a = o.get("author") or {}
    cat = a.get("category")
    is_owner, risk = CAT_MAP.get(cat, (False, 0))
    return {
        "id": "y_" + oid,
        "url": "https://realty.yandex.ru/offer/%s/" % oid,
        "city": city,
        "type": "flat",
        "rooms": rooms,
        "price": price,
        "area": area,
        "floor": floor,
        "floors_total": ftot,
        "address": addr,
        "photo_url": photo_url,
        # В каталоге Яндекса только author.encryptedPhoneNumbers — не расшифровываем.
        "phone": None,
        "description": (o.get("description") or "")[:4000],
        "is_owner": 1 if is_owner else 0,
        "agent_risk": risk,
        "published": o.get("creationDate"),
        "source": "yandex",
        "raw": {
            "offerId": oid, "price": price, "area": area,
            "roomsCount": rooms, "floorNumber": floor, "floorsCount": ftot,
            "address": addr, "geocoderAddress": geocoder_addr,
            "photo_url": photo_url, "phone": None,
            "description": o.get("description"),
            "creationDate": o.get("creationDate"),
            "cianUserId": None, "userType": cat,
            "origUrl": o.get("url"), "agentName": a.get("agentName"),
        },
    }

def captcha_hit(resp):
    """True: Яндекс отдаёт страницу капчи вместо каталога (HTTP 200!)."""
    if resp.headers.get("X-Yandex-Captcha", "").lower() == "captcha":
        return True
    m = re.search(r"<title[^>]*>(.*?)</title>", resp.text[:2000], re.S)
    return bool(m and m.group(1).strip().startswith("Вы не робот"))


def page_is_foreign(root, city, final_url=""):
    """Почему страницу каталога, полученную для города, записывать нельзя
    ('' — страница его). Яндекс на слог города без своей страницы отдаёт
    чужой каталог: staraya-kupavna, sergeev-posad и yubileyniy перенаправляют
    на Москву, «Юбилейный» одно время был Калугой — московские объявления
    попадали в базу под чужим именем (10.12.2026)."""
    if "/moskva/" in final_url and geo.name_key(city) != "москва":
        return "Яндекс перенаправил на каталог Москвы (%s)" % final_url.split("?")[0]
    page_geo = root.get("geo") if isinstance(root, dict) else None
    if not isinstance(page_geo, dict):
        return ""
    msk = page_geo.get("rgidMsk") or MSK_RGID
    is_moscow = (page_geo.get("isMsk") is True or page_geo.get("rgid") == msk
                 or geo.name_key(page_geo.get("name")) == "москва")
    if geo.name_key(city) == "москва":
        return "" if is_moscow else "Яндекс отдал каталог не Москвы (geo.name=%r)" % \
            page_geo.get("name")
    if is_moscow:
        return "Яндекс отдал каталог Москвы (geo.name=%r)" % page_geo.get("name")
    if geo.name_key(geo.CITY_REGION.get(city)) == "московская область":
        # у города Подмосковья среди субъектов страницы должна быть Московская область
        parents = [p for p in page_geo.get("parents") or [] if isinstance(p, dict)]
        subjects = [geo.name_key(p.get("name")) for p in parents
                    if str(p.get("type") or "") == "SUBJECT_FEDERATION"
                    and geo.name_key(p.get("name")) != "москва и мо"]
        if subjects and subjects[0] != "московская область":
            return "каталог принадлежит субъекту «%s», а город — в Московской области" % \
                subjects[0]
    return ""

def offer_is_moscow(o, rec, city, msk_rgid=MSK_RGID):
    """Объявление лежит в Москве, а собрали его для другого города: так его
    отметил сам Яндекс (location.populatedRgid = rgid Москвы); запас — адрес
    называет Москву или её район."""
    if geo.name_key(city) == "москва":
        return False
    loc = o.get("location") if isinstance(o.get("location"), dict) else {}
    if loc.get("populatedRgid") == msk_rgid:
        return True
    return bool(geo.foreign_moscow(loc.get("geocoderAddress") or "", city)
                or geo.foreign_moscow(rec.get("address") or "", city))


def collect_cities(targets, data, log=print, stats=None, attempted=None):
    """Сбор по городам. stats (по желанию) — счётчики для статуса: «pages» —
    успешных страниц, «blocked» — капч, «skipped» — сетевых и HTTP-сбоев.
    attempted (по желанию) — список: в него дописывается каждый город, до
    которого обход дошёл (раннер ставит метку времени только таким).
    После CAPTCHA_STREAK_CAPTCHAS капч подряд обход прекращается."""
    total, owners, blocked = 0, 0, []
    if stats is None:
        stats = {}
    streak = 0
    for city in targets:
        slug = slug_for(city)
        for tag, suffix in (("обычные", ""), ("без-посредников", "bez-posrednikov/")):
            if attempted is not None and (not attempted or attempted[-1] != city):
                attempted.append(city)
            url = "https://realty.yandex.ru/%s/kupit/kvartira/%s?sort=DATE_DESC" % (slug, suffix)
            r, skip = None, False
            for attempt in (1, 2):
                # Яндекс вешает капчу примерно на 1 запрос из 6 (флейп) и
                # после первого запроса той же сессии — свежая сессия + 1
                # повтор спасают; упорная капча → [БЛОК]
                s = make_session()
                s.headers.update({"Accept-Language": "ru-RU,ru;q=0.9"})
                try:
                    r = fetch_with_backoff(s.get, url, timeout=25)
                except Exception as e:
                    log("[ПРОПУСК] %s (%s): %s: %s" % (city, tag, type(e).__name__, e))
                    r, skip = None, True
                    break
                if captcha_hit(r) and attempt == 1:
                    time.sleep(random.uniform(2, 4))
                    continue
                break
            if skip or r is None:
                stats["skipped"] = stats.get("skipped", 0) + 1
                continue
            if r.status_code != 200:
                log("[ПРОПУСК] %s (%s): HTTP %d" % (city, tag, r.status_code))
                stats["skipped"] = stats.get("skipped", 0) + 1
                pause(6)
                continue
            if captcha_hit(r):
                log("[БЛОК] %s (%s): Яндекс отдал капчу вместо каталога" % (city, tag))
                stats["blocked"] = stats.get("blocked", 0) + 1
                if city not in blocked:
                    blocked.append(city)
                pause(6)
                # Капча стоит на IP дата-центра: если она идёт подряд, остальные
                # города в этом обходе ждут того же (24.12.2026: обход всех
                # городов по две капчи длился до 15 минут и задерживал опрос
                # горячего города). Неопробованные города остаются «на ход».
                streak += 1
                if streak >= CAPTCHA_STREAK:
                    log("[БЛОК] Яндекс: капча на %d страницах подряд — обход "
                        "закончен, остальные города ждут следующего" % streak)
                    return total, owners, blocked
                continue
            streak = 0
            root = parse_root(r.text)
            reason = page_is_foreign(root, city, getattr(r, "url", ""))
            if reason:
                log("[БЛОК] %s (%s): %s; объявления не записаны" % (city, tag, reason))
                stats["foreign_pages"] = stats.get("foreign_pages", 0) + 1
                pause(6)
                continue
            page_geo = root.get("geo") if isinstance(root, dict) else None
            msk_rgid = (page_geo.get("rgidMsk") if isinstance(page_geo, dict) else None) \
                or MSK_RGID
            uniq, foreign = {}, 0
            for o in offers_of(root) if root is not None else []:
                rec = extract(o, city)
                if rec and rec["id"] not in uniq:
                    # московское объявление в каталоге города Подмосковья — чужое
                    if offer_is_moscow(o, rec, city, msk_rgid):
                        foreign += 1
                        continue
                    uniq[rec["id"]] = rec
            if foreign:
                stats["foreign"] = stats.get("foreign", 0) + foreign
                log("[ОЧИСТКА] %s (%s): пропущено московских объявлений — %d" % (
                    city, tag, foreign))
            new = 0
            for rid, rec in uniq.items():
                if rid not in data["listings"]:
                    rec["first_seen"] = datetime.now(timezone.utc).isoformat()
                    new += 1
                rec["last_seen"] = datetime.now(timezone.utc).isoformat()
                data["listings"][rid] = rec
            cnt_owner = sum(1 for rec in uniq.values() if rec["is_owner"])
            total += len(uniq)
            owners += cnt_owner
            stats["pages"] = stats.get("pages", 0) + 1
            stats["new"] = stats.get("new", 0) + new
            log("[OK] %s (%s): найдено=%d, новых=%d, частников=%d" %
                (city, tag, len(uniq), new, cnt_owner))
            pause(6)
    return total, owners, blocked


def main():
    data = jsonstore.load_store("data/listings.json", print)
    if "listings" not in data:
        data = {"listings": data}

    test = len(sys.argv) > 1 and sys.argv[1].startswith("тест")
    if test:
        targets = ["Саратов", "Энгельс", "Одинцово"]
    else:
        targets = []
        for c in list(MAJOR_SLUGS) + cities_to_collect():
            if c not in targets:
                targets.append(c)

    total, owners, blocked = collect_cities(targets, data)
    jsonstore.dump_atomic("data/listings.json", data)
    print("ИТОГ: объектов=%d, частников=%d, всего в хранилище=%d" %
          (total, owners, len(data["listings"])))
    if blocked:
        print("ВНИМАНИЕ: Яндекс заблокировал %d городов капчей: %s" %
              (len(blocked), ", ".join(blocked)))


if __name__ == "__main__":
    main()
