# -*- coding: utf-8 -*-
"""Парсер ЦИАН v15: API поиска по региону города + HTML-запасной сбор.

Почему API (09.12.2026): HTML-страница поддомена — это одна страница по 28
объявлений в сортировке «по умолчанию», всегда одни и те же; по Одинцово от
ЦИАН не приходило ничего нового неделями, а города без поддомена ЦИАН молча
редиректит на Москву — московские объявления попадали в базу под чужим именем.
API search-offers-desktop принимает регион числом (deploy-независимый
cian_regions.json), сортировку по дате публикации и фильтр собственника.

Лимит (щуп 09.12.2026 с VPS): около 110 запросов за 25 минут — и ЦИАН на
каждый запрос отдаёт страницу «Captcha» вместо JSON. Поэтому клиент
дозирует запросы (бюджет в час, промежуток между запросами) и при капче или
403/429/439 перестаёт ходить в API на час.

Чужой каталог (10.12.2026). id региона нельзя доверять по хлебным крошкам:
для id Асбеста API пишет «Недвижимость в Екатеринбурге», и три мегаполиса
собирались по id соседних городов. Каждый оффер сверяется с городом по
адресу (geo.foreign_hub): отдельное чужое объявление пропускается, а
страница, где чужих больше половины, не записывается целиком — значит,
id региона неверен. HTML-запасной сбор (fetch_city_html) с поддомена без
своей страницы получает редирект на Москву — такой ответ тоже не пишется.
"""
import json, os, random, re, time, sys
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from httpclient import RETRY_STATUS, fetch_with_backoff, pause, session
from cities import cities_to_collect
from contacts import address_of
from geo import foreign_hub
import jsonstore


def profile_chrome_major(fallback="152"):
    """Старшая версия Chrome в TLS-профиле curl_cffi (псевдоним «chrome»)."""
    try:
        from curl_cffi.requests.impersonate import DEFAULT_CHROME, REAL_TARGET_MAP
        found = re.search(r"chrome(\d+)",
                          str(REAL_TARGET_MAP.get("chrome") or DEFAULT_CHROME or ""))
    except Exception:
        found = None
    return found.group(1) if found else fallback


# UA обязан совпадать по версии с отпечатком и sec-ch-ua (в 0.17.0 «chrome» —
# Chrome 152). С 25.12.2026 ЦИАН отдаёт капчу клиенту с UA «Chrome 126» при
# отпечатке Chrome 152 (запись 30.12), поэтому версия берётся у библиотеки.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/%s.0.0.0 Safari/537.36" % profile_chrome_major())
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                "Content-Type": "application/json", "Referer": "https://www.cian.ru/"}
API_URL = "https://api.cian.ru/search-offers/v2/search-offers-desktop/"
# id регионов — из гео-словаря ЦИАН, проверены адресами офферов (10.12.2026).
# Прежние 4777 / 4659 / 4821 были id Казани, Асбеста и Красного Села.
API_CITIES = [("Москва", 1), ("Санкт-Петербург", 2), ("Екатеринбург", 4743),
              ("Казань", 4777), ("Новосибирск", 4897), ("Краснодар", 4820)]
# Дозатор API: запросов в час с одного IP не больше API_BUDGET_PER_HOUR, между
# запросами не меньше API_MIN_GAP секунд; капча или 403/429/439 — пауза
# API_BLOCK_MINUTES. Час — это 6 обращений по Одинцову раз в 10 минут и еще
# примерно 30 по остальным городам; порог капчи выше в восемь раз.
API_BUDGET_PER_HOUR = 40
API_MIN_GAP = 4.0
API_BLOCK_MINUTES = 60
# Пауза после капчи — по счёту капч подряд (без успешного ответа между ними):
# 1 ч, 2, 3, 4, 6, 8, 10, дальше — 12 часов. Свежий запрос по заблокированному
# IP лишь продлевает блокировку: 29–30.12.2026 паузы в 1–3 часа её не сняли.
API_BLOCK_SCHEDULE = (60, 120, 180, 240, 360, 480, 600, 720)
API_BLOCK_MAX_MINUTES = API_BLOCK_SCHEDULE[-1]
_api = {"stamps": deque(), "until": 0.0, "reason": "", "streak": 0}
# Файл, где дозатор хранит отметки между процессами (None — только в памяти).
# 29.12.2026: циклы конвейера идут дочерними процессами (runner.spawn_cycle), и
# пауза после капчи, жившая лишь в памяти процесса, терялась с его выходом —
# следующий цикл через минуту снова стучался в API и получал ту же капчу:
# 2644 капчи за трое суток (27–29.12.2026) и ни одного ответа ЦИАН.
_api_state_file = None


def set_api_state_file(path):
    """Файл состояния дозатора: запросы за час, пауза, её причина, серия капч.
    Раннер задаёт его в процессе каждого цикла — так пауза переживает цикл."""
    global _api_state_file
    _api_state_file = path


def _api_load():
    path = _api_state_file
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        _api["stamps"] = deque(float(stamp) for stamp in state.get("stamps") or [])
        _api["until"] = float(state.get("until") or 0.0)
        _api["reason"] = str(state.get("reason") or "")
        _api["streak"] = int(state.get("streak") or 0)
    except (OSError, ValueError, TypeError):
        pass      # битый или нечитаемый файл — считаем по тому, что в памяти


def _api_save():
    if not _api_state_file:
        return
    try:
        jsonstore.dump_atomic(_api_state_file, {
            "stamps": list(_api["stamps"]), "until": _api["until"],
            "reason": _api["reason"], "streak": _api["streak"]}, indent=1)
    except Exception:
        pass      # файл состояния второстепенен: в памяти дозатор считает дальше


def api_blocked(now=None):
    """Сколько секунд осталось паузы API (0 — можно ходить)."""
    _api_load()
    return max(0.0, _api["until"] - (time.time() if now is None else now))


def block_minutes(streak):
    """Пауза после streak-й капчи подряд, минуты (последняя ступень — потолок)."""
    step = min(max(int(streak or 1), 1), len(API_BLOCK_SCHEDULE))
    return API_BLOCK_SCHEDULE[step - 1]


def api_block(minutes, reason, now=None):
    _api["until"] = (time.time() if now is None else now) + minutes * 60
    _api["reason"] = reason
    _api_save()


def api_wait(now=None, budget=API_BUDGET_PER_HOUR, gap=API_MIN_GAP):
    """Сколько секунд ждать до следующего запроса, чтобы остаться в бюджете
    и промежутке. Вызовивший решает: подождать или уступить место городу
    поточнее (Одинцову) и прийти следующим циклом."""
    _api_load()
    now = time.time() if now is None else now
    stamps = _api["stamps"]
    while stamps and now - stamps[0] >= 3600:
        stamps.popleft()
    wait = 0.0
    if stamps and (delta := gap - (now - stamps[-1])) > 0:
        wait = delta
    if len(stamps) >= budget:
        wait = max(wait, 3600 - (now - stamps[0]))
    return wait


def api_note(now=None):
    """Запрос отправлен — записать момент."""
    _api["stamps"].append(time.time() if now is None else now)
    _api_save()

def captcha_response(resp):
    """ЦИАН отдаёт страницу капчи с HTTP 200 — это не JSON, а блокировка."""
    head = resp.text[:4000] if resp.text else ""
    return "text/html" in (resp.headers.get("Content-Type") or "").lower() \
        or "Captcha - база объявлений" in head

def api_status():
    """Кортеж для /status: (пауза_сек, причина, запросов_за_час)."""
    _api_load()
    now = time.time()
    stamps = [s for s in _api["stamps"] if now - s < 3600]
    return api_blocked(now), _api["reason"], len(stamps)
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

def json_query(rid, page, owners_only=False, sort="creation_date_desc"):
    q = {"_type": "flatsale",
         "engine_version": {"type": "term", "value": 2},
         "region": {"type": "terms", "value": [rid]},
         # новые сверху: иначе выдача «по умолчанию» — всё время одна и та же
         "sort": {"type": "term", "value": sort},
         "page": {"type": "term", "value": page}}
    if owners_only:
        q["is_by_homeowner"] = {"type": "term", "value": True}
    return {"jsonQuery": q}

def region_id_for(city, regions=None):
    """id региона города в ЦИАН или None (город не собирается: у него нет
    своего региона, а HTML-поддомен ЦИАН молча редиректит на Москву)."""
    if regions is None:
        # импорт здесь: cian_regions сам берёт у этого модуля URL и запрос API
        import cian_regions
        regions = cian_regions.load()
    return regions.get(city)

def published_of(offer):
    """Момент появления объявления в UTC (ISO) или None: creationDate —
    московское время без зоны, запас — addedTimestamp (unix-секунды).
    Порядок важен: addedTimestamp у ЦИАН — последнее поднятие, и у 19 из 28
    собственников Одинцово он позже создания на дни и недели. Без этой
    записи у лотов ЦИАН published пуст, и лот не попадает в «опубликовано
    сегодня». Момент поднятия лежит отдельно — enrich.activated_at_of."""
    try:
        created = datetime.fromisoformat(str(offer.get("creationDate"))[:19])
    except (TypeError, ValueError):
        created = None
    if created is not None:
        # ЦИАН показывает московское время
        return (created - timedelta(hours=3)).replace(tzinfo=timezone.utc).isoformat()
    try:
        return datetime.fromtimestamp(int(offer.get("addedTimestamp")),
                                      timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None

def offers_of(payload):
    """Список офферов из ответа API (пустой, если структура не знакома)."""
    data = (payload or {}).get("data") or {}
    offers = data.get("offersSerialized") or []
    return offers if isinstance(offers, list) else []

def fetch_api(sess, body, label, now=time.time, sleep=time.sleep, max_wait=30.0):
    """Офферы (список, может быть пустым) или None, если ЦИАН не ответил.

    Ходит в API в рамках дозатора (api_wait): пауза после капчи или 403/429/
    439, бюджет запросов в час. Ждать дольше max_wait секунд не станем —
    вызовивший придёт следующим циклом."""
    if api_blocked(now()):
        return None
    wait = api_wait(now())
    if wait > max_wait:
        return None
    if wait > 0:
        sleep(wait)
    try:
        r = sess.post(API_URL, json=body, timeout=25)
    except Exception as e:
        print("[WARN] %s: %s" % (label, type(e).__name__))
        return None
    api_note(now())
    if captcha_response(r):
        # капча подряд (без успешного ответа между ними) — пауза длиннее:
        # свежий запрос на заблокированный IP лишь продлевает блокировку
        _api["streak"] = int(_api.get("streak") or 0) + 1
        minutes = block_minutes(_api["streak"])
        api_block(minutes, "капча", now())
        print("[БЛОК] %s: ЦИАН отдал страницу капчи — пауза API на %d минут" % (
            label, minutes))
        return None
    if r.status_code != 200:
        if r.status_code in RETRY_STATUS:
            api_block(API_BLOCK_MINUTES, "HTTP %d" % r.status_code, now())
        print("[WARN] %s: HTTP %d" % (label, r.status_code))
        return None
    try:
        offers = r.json()
    except ValueError:
        print("[WARN] %s: ответ не JSON" % label)
        return None
    if _api.get("streak"):
        _api["streak"] = 0
        _api_save()
    return offers_of(offers)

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
            # у города может не быть своей страницы: ЦИАН молча перенаправляет
            # на Москву, и её объявления попадали в базу под чужим именем
            final = str(getattr(r, "url", "") or "")
            if final.startswith("http") and slug not in final.split("//", 1)[-1]:
                print("[ПРОПУСК] %s: поддомен отдаёт чужой каталог (%s)" % (
                    label, final.split("?")[0][:90]))
                return [], set()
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

def merge_offer(city, offer, listings, seen, owners, owner=False):
    """Один оффер API в общее хранилище (listings/owners/seen). True — лот
    новый. Момент публикации дописывается один раз и не меняется дальше."""
    lid = str(offer.get("id") or "")
    if not lid:
        return False
    fresh = lid not in seen
    if fresh:
        seen.add(lid)
        prev = {}
    else:
        prev = listings.get(lid)
        if not isinstance(prev, dict):
            prev = {}
    old_raw = prev.get("raw")
    if isinstance(old_raw, dict) and old_raw:
        merged = dict(old_raw)
        merged.update(offer)
        payload = merged
    else:
        payload = offer
    prev["city"] = city
    prev["raw"] = payload
    if not prev.get("published"):
        moment = published_of(offer)
        if moment:
            prev["published"] = moment
    prev["last_seen"] = datetime.now(timezone.utc).isoformat()
    listings[lid] = prev
    if owner:
        owners[lid] = city
    return fresh

def foreign_offer(offer, city):
    """Чужой город-хаб, если адрес оффера называет его; '' — оффер своего
    города или адрес населённого пункта не называет."""
    return foreign_hub(address_of(offer, offer), city)

def own_offers(offers, city, label, log=print):
    """(офферы города, страница — чужой каталог). Отдельное чужое объявление —
    продавец разместил не туда: оно не записывается. Чужих больше половины
    страницы — регион отдаёт чужой каталог (10.12.2026: id «Екатеринбурга»
    отдавал Казань), тогда не записывается вся страница."""
    own, foreign = [], {}
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        hub = foreign_offer(offer, city)
        if hub:
            foreign[hub] = foreign.get(hub, 0) + 1
        else:
            own.append(offer)
    if not foreign:
        return own, False
    hub, count = max(foreign.items(), key=lambda item: item[1])
    total = len(own) + sum(foreign.values())
    if count >= 3 and count * 2 >= total:
        log("[ОШИБКА] %s: регион отдаёт чужой каталог — %s (%d из %d); "
            "объявления не записаны, проверьте id региона" % (label, hub, count, total))
        return [], True
    log("[ОЧИСТКА] %s: пропущено чужих объявлений — %d (%s)" % (
        label, sum(foreign.values()),
        ", ".join("%s: %d" % item for item in sorted(foreign.items()))))
    return own, False

def collect_city_api(sess, city, rid, listings, owners, seen, log=print, fetch=None,
                     pages=1, with_all=False):
    """Город через API: новейшие по дате публикации собственники (pages
    страниц), затем по желанию одна страница всех объявлений (нужна детектору
    агентов и отметке «снято»).

    Возвращает (найдено, новых) или None, если API недоступен — капча, лимит
    запросов: город придёт следующим циклом, HTML-запасного сбора нет, он
    подмешивал Москву под чужим именем. (0, 0) — регион отдаёт чужой каталог:
    записывать нечего, журнал показывает причину."""
    fetcher = fetch or fetch_api
    passes = [(True, page) for page in range(1, pages + 1)]
    if with_all:
        passes.append((False, 1))
    found = fresh = 0
    for owners_only, page in passes:
        label = "%s (api%s, стр.%d)" % (city, ", собственники" if owners_only else "", page)
        offers = fetcher(sess, json_query(rid, page, owners_only), label)
        if offers is None:
            return None
        kept, foreign_catalog = own_offers(offers, city, label, log)
        if foreign_catalog:
            return 0, 0
        for offer in kept:
            if merge_offer(city, offer, listings, seen, owners, owner=owners_only):
                fresh += 1
        found += len(offers)
        pause(2)
    log("[OK] %s (api): найдено=%d, новых=%d" % (city, found, fresh))
    return found, fresh

# городов сбора хватает один разовый прогон: бюджет минус мегаполисы
# (6 городов × 2 прохода × 2 страницы)
STANDALONE_BATCH = max(1, API_BUDGET_PER_HOUR - 4 * len(API_CITIES))

def collect_order(cities, hot="Одинцово", now=None, batch=STANDALONE_BATCH):
    """Города сбора в порядке обхода разового прогона: горячий город первым,
    затем по кругу порциями, которые прогон успевает; порция сдвигается каждые
    6 часов (интервал планировщика). Бюджета API хватает на 16 городов за
    прогон, а городов сбора больше сорока: без круга каждый прогон доставал
    бы одни и те же первые города, а хвост не собирался никогда."""
    rest = [city for city in cities if city != hot]
    if not rest:
        return list(cities)
    turns = -(-len(rest) // max(1, batch))
    stamp = datetime.now(timezone.utc).timestamp() if now is None else now
    start = int(stamp // 21600) % turns * batch
    return ([hot] if hot in cities else []) + rest[start:] + rest[:start]

def main():
    print("[INFO] Парсер ЦИАН v15 стартует")
    # одиночный запуск (оркестратор, руки) делит с конвейером паузу после капчи:
    # тот же файл состояния дозатора (29.12.2026)
    set_api_state_file(os.path.join("data", "cian_api_state.json"))
    sess = session()
    sess.headers.update(BASE_HEADERS)
    listings, owners, seen = OrderedDict(), OrderedDict(), set()

    test = len(sys.argv) > 1 and sys.argv[1].startswith("тест")
    per_city = ["Саратов", "Энгельс", "Одинцово"] if test else cities_to_collect()

    # 1) города сбора: API по региону города, горячий первым, затем круг.
    #    Города без своего региона пропускаем — своего каталога в API у них
    #    нет, а HTML-поддомен ЦИАН редиректит на Москву.
    for city in collect_order(per_city):
        rid = region_id_for(city)
        if not rid:
            print("[ПРОПУСК] %s: у города нет своего региона в ЦИАН (cian_regions.json)" % city)
            continue
        if collect_city_api(sess, city, rid, listings, owners, seen) is None:
            print("[ПРОПУСК] %s: лимит запросов API — город придёт следующим прогоном" % city)
        pause(5)

    # 2) API-мегаполисы: два прохода (все, потом только собственники) —
    #    остатком бюджета запросов
    for owners_only in (False, True):
        for name, rid in API_CITIES:
            for page in (1, 2):
                label = "%s%s стр.%d" % (name, " (собственники)" if owners_only else "", page)
                offers = fetch_api(sess, json_query(rid, page, owners_only), label)
                if offers is None:
                    continue
                kept, foreign_catalog = own_offers(offers, name, label)
                for it in kept:
                    if not isinstance(it, dict) or not it.get("id"):
                        continue
                    lid = str(it["id"])
                    if lid not in seen:
                        seen.add(lid)
                        listings[lid] = {"city": name, "raw": it}
                    listings[lid]["last_seen"] = datetime.now(timezone.utc).isoformat()
                    if owners_only:
                        owners[lid] = name
                print("[OK] %s: найдено=%d, накоплено собственников=%d" % (
                    label, 0 if foreign_catalog else len(offers), len(owners)))
                pause(14)

    print("ИТОГ: объектов=%d, собственников=%d" % (len(listings), len(owners)))
    # слияние с существующим хранилищем: не выбрасывать данные Яндекса и прежние записи
    store_path = os.path.join("data", "listings.json")
    if os.path.exists(store_path):
        try:
            # битый файл не теряет данные Яндекса: целые записи спасаются
            prev = jsonstore.load_store(store_path, print)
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
    jsonstore.dump_atomic(store_path, {"listings": listings, "owners": list(owners.keys())},
                          indent=1)
    print("Сохранено: " + os.path.abspath(store_path))

if __name__ == "__main__":
    main()
