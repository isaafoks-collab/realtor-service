# -*- coding: utf-8 -*-
"""Публичная карточка объекта Росреестра (блок 4.3 и 4.5 мастер-промпта, 29.12.2026).

Бесплатно и без ключей — два публичных запроса, те же, что выполняет
библиотека GregEremeev/rosreestr-api (BSD-3; использована как документация
форматов, её код не переносился):
- поиск объектов по адресу: lk.rosreestr.ru/account-back/address/search —
  нужен номер помещения, отдаёт кадастровые номера;
- карточка объекта: nspd.gov.ru/api/geoportal/v2/search/geoportal —
  кадастровый номер, площадь, кадастровая стоимость, статус учёта, этаж,
  назначение, форма собственности, даты. По адресу без квартиры сервис
  отдаёт карточку дома (и первые помещения в нём).

Чего здесь нет и не будет: обременений и арестов (только выписка ЕГРН —
госпошлина, аккаунт и деньги мастера), ФИО собственника (ЕГРН, только с
согласия человека), «экспресс-проверки Домклик» (чужой сервис со входом по
телефону — не автоматизируем). Карточка в ленте говорит об этом прямо.

TLS nspd.gov.ru: цепочка идёт к Russian Trusted Root CA, которого нет в
бандле Mozilla/certifi и в хранилище сервера. Корень лежит файлом в проекте
(deploy/certs), его отпечаток (SHA-256 DER) закреплён константой ниже; файл
сверяется с отпечатком при каждом обращении и доверяется только отдельной
сессии, которая ходит лишь на nspd.gov.ru. Остальной исходящий трафик проекта
этот корень не видит. Не совпал отпечаток — карточка НСПД недоступна, остаётся
поиск кадастрового номера через lk.rosreestr.ru (там обычный бандл).
"""
import base64
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

import httpclient
from curl_cffi import CurlOpt

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
RU_ROOT_FILE = os.path.join(ROOT_DIR, "deploy", "certs",
                            "russian-trusted-root-ca-2022.pem")
# SHA-256 DER-сертификата Russian Trusted Root CA (действует до 27.02.2032);
# сверен с независимой публичной копией (github.com/koenrh/russian-trusted-root-ca)
RU_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
NSPD_HOST = "nspd.gov.ru"
NSPD_SEARCH = "https://nspd.gov.ru/api/geoportal/v2/search/geoportal"
NSPD_HEADERS = {"Referer": "https://nspd.gov.ru/map?thematic=PKK",
                "Accept": "application/json"}
LK_SEARCH = "https://lk.rosreestr.ru/account-back/address/search"
LK_HEADERS = {"Accept": "application/json, text/plain, */*"}
CATEGORY_BUILDING, CATEGORY_PREMISE = 36369, 37163

# площадь в объявлении часто округлена: расхождение в пределах большего из
# двух допусков считается совпадением
AREA_TOLERANCE_M2 = 0.6
AREA_TOLERANCE_SHARE = 0.02
CACHE_DAYS = 30
MIN_GAP_SEC = 1.5           # между исходящими запросами — сервис чужой
REQUEST_TIMEOUT = 20

CACHE_SQL = ("CREATE TABLE IF NOT EXISTS object_checks ("
             " key TEXT PRIMARY KEY,"
             " payload TEXT NOT NULL,"
             " checked_at TEXT NOT NULL"
             ")")
CACHE_GET_SQL = "SELECT payload, checked_at FROM object_checks WHERE key = ?"
CACHE_PUT_SQL = ("INSERT OR REPLACE INTO object_checks (key, payload, checked_at) "
                 "VALUES (?, ?, ?)")

_lock = threading.Lock()
_last_request = [0.0]


class RosreestrError(Exception):
    """Сервис недоступен или не отдал данные — карточка не получена."""


# --- корень и сессии --------------------------------------------------------

def der_fingerprint(pem):
    """SHA-256 DER-сертификата из PEM-текста; нет тела — пустая строка."""
    match = re.search(rb"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----",
                      pem or b"", re.S)
    if not match:
        return ""
    try:
        der = base64.b64decode(re.sub(rb"\s+", b"", match.group(1)))
    except (ValueError, TypeError):
        return ""
    return hashlib.sha256(der).hexdigest()


def root_ok():
    """Файл корня на месте и его отпечаток равен закреплённому."""
    try:
        pem = pathlib.Path(RU_ROOT_FILE).read_bytes()
    except OSError:
        return False
    return der_fingerprint(pem) == RU_ROOT_SHA256


def nspd_bundle(data_dir="data"):
    """Путь к бандлу для сессии НСПД: бандл проекта + русский корень.
    Файл пересобирается, только когда содержимое изменилось."""
    try:
        pem = pathlib.Path(RU_ROOT_FILE).read_bytes()
    except OSError as error:
        raise RosreestrError("файл корня не читается: %s" % type(error).__name__)
    if der_fingerprint(pem) != RU_ROOT_SHA256:
        raise RosreestrError("корень Russian Trusted Root CA не совпал с отпечатком")
    base = httpclient._ca_path()      # тот же бандл, что у остальных парсеров
    if not base or not os.path.exists(base):
        raise RosreestrError("основной бандл CA недоступен")
    body = pathlib.Path(base).read_bytes()
    if not body.endswith(b"\n"):
        body += b"\n"
    wanted = body + pem.rstrip(b"\r\n") + b"\n"
    folder = pathlib.Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "ca-nspd.pem"
    try:
        if not target.exists() or target.read_bytes() != wanted:
            temp = folder / "ca-nspd.pem.tmp"
            temp.write_bytes(wanted)
            os.replace(temp, target)
        return str(target)
    except OSError as error:
        raise RosreestrError("бандл не записан: %s" % type(error).__name__)


def nspd_session(data_dir="data"):
    """Сессия, доверяющая русскому корню; используется только для nspd.gov.ru."""
    options = {CurlOpt.CAINFO: nspd_bundle(data_dir).encode()}
    return httpclient.requests.Session(impersonate="chrome", curl_options=options)


def _pace():
    """Не чаще одного запроса в MIN_GAP_SEC ко всем сервисам Росреестра."""
    with _lock:
        wait = _last_request[0] + MIN_GAP_SEC - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()


def _get_json(session, url, params, headers):
    _pace()
    try:
        response = session.get(url, params=params, headers=headers,
                               timeout=REQUEST_TIMEOUT, allow_redirects=False)
    except Exception as error:  # noqa: BLE001 - любая сетевая ошибка — «нет карточки»
        raise RosreestrError("%s: %s" % (type(error).__name__, str(error)[:120]))
    if response.status_code != 200:
        raise RosreestrError("HTTP %d" % response.status_code)
    try:
        return response.json()
    except ValueError:
        raise RosreestrError("ответ не JSON")


# --- запросы сервисов -------------------------------------------------------

def nspd_features(query, data_dir="data"):
    """Карточки НСПД по кадастровому номеру или адресу: свойства объектов."""
    body = _get_json(nspd_session(data_dir), NSPD_SEARCH,
                     {"thematicSearchId": 1, "query": query}, NSPD_HEADERS)
    data = body.get("data") if isinstance(body, dict) else None
    features = data.get("features") if isinstance(data, dict) else None
    return [feature.get("properties") or {} for feature in features or []
            if isinstance(feature, dict)]


def lk_matches(term):
    """Поиск по адресу (lk.rosreestr.ru): [{cadnum, name, type, actual}]."""
    body = _get_json(httpclient.session(), LK_SEARCH, {"term": term}, LK_HEADERS)
    if not isinstance(body, list):
        return []
    return [{"cadnum": str(item.get("cadnum") or ""),
             "name": str(item.get("full_name") or ""),
             "type": str(item.get("type") or ""),
             "actual": item.get("actual")}
            for item in body if isinstance(item, dict)]


# --- разбор карточек --------------------------------------------------------

def _number(value):
    try:
        value = float(str(value).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return None
    return round(value, 2)


def _date(value):
    match = re.match(r"\s*(\d{4}-\d{2}-\d{2})", str(value or ""))
    return match.group(1) if match else ""


def parse_premise(options):
    """Карточка помещения (квартиры) — только то, что показывает сервис."""
    options = options or {}
    floors = options.get("floor")
    if isinstance(floors, list):
        floors = floors[0] if floors else None
    return {
        "kind": "premise",
        "cadnum": str(options.get("cad_number") or ""),
        "area": _number(options.get("area")),
        "cost_value": _number(options.get("cost_value")),
        "cost_index": _number(options.get("cost_index")),
        "status": str(options.get("common_data_status") or ""),
        "floor": str(floors or ""),
        "type": str(options.get("params_type") or ""),
        "purpose": str(options.get("purpose") or ""),
        "ownership_type": str(options.get("ownership_type") or ""),
        "parent_cadnum": str(options.get("parent_cad_number") or ""),
        "registration_date": _date(options.get("registration_date")),
        "cancel_date": _date(options.get("cancel_date")),
        "address": str(options.get("readable_address") or ""),
    }


def parse_building(options):
    """Карточка дома: год, этажность, материал, назначение, стоимость."""
    options = options or {}
    return {
        "kind": "building",
        "cadnum": str(options.get("cad_num") or options.get("cad_number") or ""),
        "floors": str(options.get("floors") or ""),
        "year": str(options.get("year_commisioning") or options.get("year_built") or ""),
        "materials": str(options.get("materials") or ""),
        "purpose": str(options.get("purpose") or ""),
        "cost_value": _number(options.get("cost_value")),
        "cost_index": _number(options.get("cost_index")),
        "address": str(options.get("readable_address") or ""),
    }


def pick_premise(features, flat=None):
    """Помещение из ответа: сначала квартира; когда известен номер квартиры —
    только помещение, в адресе которого она и стоит (иначе сервис нашёл не
    ту квартиру, а первую попавшуюся в доме)."""
    premises = [feature for feature in features
                if feature.get("category") == CATEGORY_PREMISE]
    cards = [parse_premise(feature.get("options")) for feature in premises]
    cards = [card for card in cards if card["cadnum"]]
    if flat:
        cards = [card for card in cards if premise_is_flat(card, flat)]
        return cards[0] if cards else None
    for card in cards:
        if card["type"].lower() == "квартира":
            return card
    return cards[0] if cards else None


def pick_building(features):
    for feature in features:
        if feature.get("category") == CATEGORY_BUILDING:
            card = parse_building(feature.get("options"))
            if card["cadnum"]:
                return card
    return None


# --- адрес, квартира, сверки ------------------------------------------------

def normalize_address(address):
    """Адрес из объявления → строка запроса: без «Россия», с одинарными пробелами."""
    text = re.sub(r"\s+", " ", str(address or "")).strip()
    text = re.sub(r"^Россия,\s*", "", text, flags=re.I)
    return text[:300]


def normalize_flat(flat):
    """Номер квартиры: цифры и строчная буква («12а»); пусто или мусор — None."""
    text = re.sub(r"\s+", "", str(flat or "")).lower()
    if not re.fullmatch(r"\d{1,4}[а-яa-z]?", text):
        return None
    return text or None


def premise_is_flat(card, flat):
    """В адресе помещения стоит та же квартира («…, д. 10, кв. 50»)."""
    match = re.search(r"кв\.?\s*(\d{1,4}[а-яa-z]?)\s*$", card.get("address") or "", re.I)
    return bool(match) and match.group(1).lower() == str(flat).lower()


def valid_cadnum(value):
    """«50:20:0070227:11136» — кадастровый номер из объявления, иначе None."""
    text = re.sub(r"\s+", "", str(value or "")).upper()
    return text if re.fullmatch(r"\d\d:\d\d:\d{6,7}:\d{1,10}", text) else None


def floor_of(value):
    """«11/Этаж» → 11; «—» → None."""
    match = re.match(r"\s*(\d{1,3})", str(value or ""))
    return int(match.group(1)) if match else None


def area_check(declared, cadastral):
    """Сверка площади объявления с кадастровой.

    status: match / mismatch / unknown; diff — «в ЕГРН минус в объявлении».
    """
    try:
        declared, cadastral = float(declared), float(cadastral)
    except (TypeError, ValueError):
        return {"status": "unknown", "declared": None, "cadastral": None,
                "diff": None, "limit": None}
    limit = max(AREA_TOLERANCE_M2, AREA_TOLERANCE_SHARE * cadastral)
    diff = cadastral - declared
    return {"status": "mismatch" if abs(diff) > limit else "match",
            "declared": declared, "cadastral": cadastral,
            "diff": round(diff, 2), "limit": round(limit, 2)}


def compare(declared, actual):
    """Сверка двух чисел (этаж): match / mismatch / unknown."""
    try:
        declared, actual = float(declared), float(actual)
    except (TypeError, ValueError):
        return {"status": "unknown", "declared": None, "actual": None}
    return {"status": "match" if declared == actual else "mismatch",
            "declared": declared, "actual": actual}


def lookup(address, flat=None, nspd=None, lk=None, cadnum=None):
    """Карточка по адресу: дом — всегда, помещение — когда известна квартира
    или кадастровый номер из объявления (тогда помещение ищется по номеру —
    точно, без угадывания по адресу).

    nspd и lk — функции запросов (по умолчанию настоящие); тесты подставляют
    свои. Ни одна ошибка не бросает наружу: карточка приходит с note.
    """
    nspd = nspd or nspd_features
    lk = lk or lk_matches
    address = normalize_address(address)
    flat = normalize_flat(flat)
    cadnum = valid_cadnum(cadnum)
    out = {"address": address, "flat": flat, "cadnum": cadnum, "building": None,
           "premise": None, "candidates": [], "source": None, "note": ""}
    errors = []

    if cadnum:
        try:
            out["premise"] = pick_premise(nspd(cadnum))
            if out["premise"]:
                out["source"] = "nspd"
        except RosreestrError as error:
            errors.append("НСПД: %s" % error)
        if out["premise"] is None and not errors:
            errors.append("НСПД не нашёл объект с кадастровым номером %s" % cadnum)

    if flat and out["premise"] is None:
        premise_query = "%s, кв. %s" % (address, flat)
        try:
            out["premise"] = pick_premise(nspd(premise_query), flat)
            if out["premise"]:
                out["source"] = "nspd"
        except RosreestrError as error:
            errors.append("НСПД: %s" % error)
        if out["premise"] is None and not errors:
            errors.append("НСПД не нашёл квартиру %s по этому адресу" % flat)
        if out["premise"] is None:
            try:
                out["candidates"] = lk(premise_query)[:5]
                if out["candidates"] and not out["source"]:
                    out["source"] = "lk"
            except RosreestrError as error:
                errors.append("поиск по адресу: %s" % error)

    parent = (out["premise"] or {}).get("parent_cadnum")
    for query in (parent, address):
        if not query or out["building"]:
            continue
        try:
            out["building"] = pick_building(nspd(query))
            if out["building"] and not out["source"]:
                out["source"] = "nspd"
        except RosreestrError as error:
            errors.append("НСПД: %s" % error)

    out["note"] = "; ".join(dict.fromkeys(errors))
    if not out["premise"] and not out["building"] and not out["candidates"]:
        if not out["note"]:
            out["note"] = "Росреестр не нашёл объект по этому адресу"
        out["note"] += ". Попробуйте номер квартиры" if not flat else \
            ". Уточните номер квартиры или адрес (улица, дом, корпус)"
    return out


# --- кэш --------------------------------------------------------------------

def cache_key(address, flat, cadnum=None):
    cadnum = valid_cadnum(cadnum)
    if cadnum:
        return "cadnum:%s" % cadnum
    address = normalize_address(address)
    flat = normalize_flat(flat)
    return "flat:%s|%s" % (address, flat) if flat else "addr:%s" % address


def cached(db_path, key, now=None, refresh=False):
    """Прошлая карточка из object_checks (свежая — не старше CACHE_DAYS)."""
    if refresh or not db_path:
        return None
    moment = datetime.now(timezone.utc) if now is None else now
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        conn.execute(CACHE_SQL)
        row = conn.execute(CACHE_GET_SQL, (key,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row:
        return None
    try:
        checked = datetime.fromisoformat(str(row[1]))
        payload = json.loads(row[0])
    except ValueError:
        return None
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    if not 0 <= (moment - checked).days <= CACHE_DAYS:
        return None
    return payload if isinstance(payload, dict) else None


def remember(db_path, key, payload, now=None):
    if not db_path:
        return
    stamp = (datetime.now(timezone.utc) if now is None else now).isoformat()
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        conn.execute(CACHE_SQL)
        conn.execute(CACHE_PUT_SQL, (key, json.dumps(payload, ensure_ascii=False), stamp))
        conn.commit()
    except sqlite3.Error:
        pass      # кэш второстепенен: без него просто ещё один запрос
    finally:
        conn.close()


def check(db_path, address, flat=None, declared_area=None, declared_floor=None,
          refresh=False, now=None, nspd=None, lk=None, cadnum=None):
    """Карточка объекта для лота: из кэша или из Росреестра, со сверками
    площади и этажа с объявлением."""
    key = cache_key(address, flat, cadnum)
    result = cached(db_path, key, now=now, refresh=refresh)
    if result is None:
        result = lookup(address, flat, nspd=nspd, lk=lk, cadnum=cadnum)
        if result["premise"] or result["building"] or result["candidates"]:
            remember(db_path, key, result, now=now)
    out = dict(result)
    out["checked_at"] = (datetime.now(timezone.utc) if now is None else now).isoformat()
    premise = out.get("premise") or {}
    out["area"] = area_check(declared_area, premise.get("area"))
    out["floor"] = compare(declared_floor, floor_of(premise.get("floor")))
    return out
