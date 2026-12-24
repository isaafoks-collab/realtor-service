# -*- coding: utf-8 -*-
"""Гильотина владельца: verdict 1/2/-1 по всем лотам.

Правила — в owner_rules.json, не в коде. Смысл:
  1  — собственник;
  2  — агент/агентство;
  -1 — недостаточно данных (честное «не знаем», не мусор).

Сильные (hard) агентские признаки — это ИЛИ:
  * user.isAgent = true;
  * userType / author_type агентский или застройщика. realtor_not_commerce —
    тип частных собственников в API ЦИАН (23.12.2026): агентским не считается,
    лот решается по флагам площадки (isAgent, isByHomeowner);
  * isByHomeowner = false — только явный false (0), NULL сюда не входит;
  * автор называет себя агентом/риэлтором в тексте объявления
    (text_agent.self_identification);
  * human_marked_agent — лот пометил человек после звонка (mark_call.py).

Коллтрекинг площадки (isCalltrackingEnabled и номер коллтрекинга) агентским
сигналом не считается: ЦИАН включает его и собственникам (23.12.2026).

Если hard-признак сработал, verdict=1 невозможен, даже когда стоит
isByHomeowner=true — это общее правило отсечения, а не точечный хак.

Три правила пересчёта:
  * вердикт считается по всем доказательствам лота — строка listings, оффер
    из listings.json и сырые записи источников (raw_listings) — одной функцией
    verdict_for; полный прогон и пересчёт при слиянии не расходятся;
  * hard-признак не забывается: сработавшее правило остаётся в verdict_rules,
    даже если данные источника потом пропали («только id», обрезанный анонс).
    Два уточнения (23.12.2026): выключенное правило свою память не вспоминает;
    память правила типа (user_type_agent) снимается, когда оффер на месте и
    называет собственнический тип — так снимается память старого правила
    «realtor_not_commerce = агент»;
  * метка человека (human_marked_agent) финальна — автоматика её не трогает.

NULL-поля — soft-данные: они могут добавить вес, но сами вердикт не дают.
В verdict_rules пишется, какие именно правила сработали.

Запуск:
    python owner_classifier.py                         # dry-run
    python owner_classifier.py --apply                 # запись
    python owner_classifier.py --city Одинцово         # только город
    python owner_classifier.py --limit 100 --apply     # пробный прогон
    python owner_classifier.py --only-null --apply     # только verdict IS NULL
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from functools import lru_cache

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import db_schema
from contacts import listing_url
from enrich import raw_of

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_JSON = os.path.join(ROOT, "data", "listings.json")
RULES_PATH = os.path.join(ROOT, "owner_rules.json")

# Приоритет источников при слиянии доказательств: меньше — раньше.
SOURCE_PRIORITY = {"cian": 0, "yandex": 1, "telegram": 2, "vk": 3}
SOCIAL_SOURCES = ("telegram", "vk")

# Единственное условие «этот лот можно показывать риэлтору» (инвариант 4
# MASTER_PLAN). Его же используют поиск, бот, дайджест, очередь уведомлений
# и витрина: is_owner=1 для этого недостаточен — по нему в выдачу попадали
# агенты (Фаза 3, 01.12.2026: 1479 лотов в подборке бота).
OWNER_SQL = "verdict = 1"

# Hard-правила по полям площадки. Порядок = порядок имён в verdict_rules.
PLATFORM_HARD_RULES = ("user_is_agent", "user_type_agent", "author_type_agent",
                       "is_by_homeowner_false", "calltracking_platform")
# Выключатель каждого платформенного правила в hard_agent (без имени — включено
# всегда). Выключенное правило и память свою не вспоминает: иначе его не
# отключить — старые записи держали бы лот агентом навсегда.
PLATFORM_RULE_SWITCHES = {"user_is_agent": "user_is_agent",
                          "is_by_homeowner_false": "is_by_homeowner_false",
                          "calltracking_platform": "calltracking_enabled"}

# Латинские буквы-двойники внутри русских слов («пpодaжа oт cобственника»).
_LATIN_LOOKALIKES = str.maketrans("aceopxhkmty", "асеорхнкмту")

# При слиянии источников сильное значение побеждает слабому.
_STRONGER = {"isAgent": True, "isByHomeowner": False,
             "isCalltrackingEnabled": True}


# --- Конфиг и данные --------------------------------------------------------

def load_rules(path=RULES_PATH):
    with open(path, encoding="utf-8") as handle:
        rules = json.load(handle)
    if "hard_agent" not in rules or "soft_agent" not in rules:
        raise ValueError("owner_rules.json: нет hard_agent/soft_agent")
    return rules


def load_listings(path=DEFAULT_JSON):
    if not path or not os.path.exists(path):
        return {}
    data = json.load(open(path, encoding="utf-8"))
    return data.get("listings", data) or {}


def phone_key(value):
    """+7 (932) 691-04-28 -> 9326910428. Мусор -> None."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def as_int01(value):
    """True/1 -> 1, False/0 -> 0, остальное -> None."""
    if value is True or (isinstance(value, int) and not isinstance(value, bool)
                         and value == 1):
        return 1
    if value is False or (isinstance(value, int) and not isinstance(value, bool)
                          and value == 0):
        return 0
    return None


def author_of(raw):
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    return user.get("cianUserId") or user.get("userId") or user.get("id")


def build_author_stats(listings):
    """Автор -> сколько лотов и в скольких городах (по listings.json)."""
    stats = {}
    for _, rec in listings.items():
        raw = raw_of(rec or {})
        author = author_of(raw)
        if not author:
            continue
        key = str(author)
        entry = stats.setdefault(key, {"count": 0, "cities": set()})
        entry["count"] += 1
        city = (rec or {}).get("city")
        if city:
            entry["cities"].add(city)
    return stats


def build_phone_counts(conn):
    """Телефон -> сколько лотов в базе. Нормализуем к 10 цифрам."""
    counts = Counter()
    for phone, number in conn.execute(
            "SELECT phone, COUNT(*) FROM listings "
            "WHERE phone IS NOT NULL AND phone <> '' GROUP BY phone"):
        key = phone_key(phone)
        if key:
            counts[key] += number
    return counts


# --- Текст ------------------------------------------------------------------

def match_text(value):
    """Текст для поиска маркеров: нижний регистр, двойники -> кириллица.

    Без нормализации в анонсах с подменой букв не находятся ни маркеры
    собственника, ни отрицания («бeз кoмиccии»).
    """
    return str(value or "").lower().translate(_LATIN_LOOKALIKES)


@lru_cache(maxsize=None)
def _pattern(text):
    return re.compile(text, re.IGNORECASE)


def _rule_names(rule_text):
    return [name.strip() for name in (rule_text or "").split(";")
            if name.strip()]


def _text_group(rules, name):
    return (rules.get("text_agent") or {}).get(name) or {}


def _text_hits(group, text):
    """Имя правила текстовой группы, если текст подходит под шаблон."""
    if not text:
        return []
    for pattern in group.get("patterns") or []:
        if _pattern(pattern).search(text):
            return [group["rule"]]
    return []


def hard_rule_names(rules):
    """Все имена hard-правил: их классификатор не забывает. Выключенное
    платформенное правило в список не входит — его память не вспоминается."""
    hard = rules["hard_agent"]
    names = [name for name in PLATFORM_HARD_RULES
             if hard.get(PLATFORM_RULE_SWITCHES.get(name, ""), True)]
    for name in (hard.get("human_mark_rule"),
                 _text_group(rules, "self_identification").get("rule")):
        if name and name not in names:
            names.append(name)
    return names


def human_marked(rule_text, rules):
    """True, если в verdict_rules стоит метка человека (mark_call.py)."""
    rule = rules["hard_agent"].get("human_mark_rule")
    return bool(rule) and rule in _rule_names(rule_text)


# --- Правила ----------------------------------------------------------------

def _user_type_is_owner(user_type, rules):
    """Тип автора назван собственническим (hard_agent.user_types_owner)."""
    user_type = (user_type or "").strip().lower()
    owners = {str(item).strip().lower() for item in
              rules["hard_agent"].get("user_types_owner") or []}
    return user_type in owners


def _user_type_is_agent(user_type, rules):
    user_type = (user_type or "").strip().lower()
    if not user_type:
        return False
    allowed = {str(item).strip().lower()
               for item in rules["hard_agent"].get("user_types", [])}
    if user_type in allowed:
        return True
    # Собственнический тип не агентский, даже когда начинается с realtor_
    # (у ЦИАН realtor_not_commerce — частные собственники, 23.12.2026).
    if _user_type_is_owner(user_type, rules):
        return False
    # Любые будущие realtor_* — агентские, даже если не перечислены.
    return user_type == "realtor" or user_type.startswith("realtor_")


def _author_is_agent(author_type, rules):
    value = (author_type or "").strip().upper()
    if not value:
        return False
    allowed = {str(item).strip().upper()
               for item in rules["hard_agent"].get("author_types", [])}
    return value in allowed


def _author_is_owner(author_type, rules):
    value = (author_type or "").strip().upper()
    if not value:
        return False
    allowed = {str(item).strip().upper()
               for item in rules["owner_signals"].get("author_types", [])}
    return value in allowed


def classify(row, rec, rules, phone_counts, author_stats):
    """Один лот -> (verdict, 'правило; правило', soft_score).

    row — колонки listings вместе с прежними verdict/verdict_rules (память
    сильных признаков), rec — {"raw": оффер, "phone": ...}.
    """
    row = row or {}
    rec = rec or {}
    raw = raw_of(rec)
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    stored = set(_rule_names(row.get("verdict_rules")))

    # Метка человека финальна: автоматика её не пересматривает и не дополняет.
    human_rule = rules["hard_agent"].get("human_mark_rule")
    if human_marked(row.get("verdict_rules"), rules):
        return 2, human_rule, 0

    hard, soft, owner = [], [], []
    soft_score = 0
    known_hard = hard_rule_names(rules)

    # Память сильных признаков: данные источника приходят и уходят,
    # а агентом лот был и остаётся.
    hard += [name for name in known_hard if name in stored]

    # Память правила типа сверяется с оффером, пока оффер на месте (23.12.2026):
    # до этого дня realtor_not_commerce считался агентским, и память
    # user_type_agent держала агентами частных собственников ЦИАН. Оффер
    # называет собственнический тип — память снимается; настоящий агент и так
    # ловится по флагам площадки (isAgent, isByHomeowner=false) ниже. Данных
    # нет («только id») — память работает как прежде.
    if "user_type_agent" in hard and _user_type_is_owner(
            user.get("userType"), rules):
        hard.remove("user_type_agent")

    # --- Сильные агентские сигналы ---
    if rules["hard_agent"].get("user_is_agent") and user.get("isAgent") is True:
        hard.append("user_is_agent")

    if _user_type_is_agent(user.get("userType"), rules):
        hard.append("user_type_agent")

    if _author_is_agent(row.get("author_type"), rules):
        hard.append("author_type_agent")

    homeowner = row.get("is_by_homeowner")
    if homeowner is None:
        homeowner = raw.get("isByHomeowner")
    homeowner = as_int01(homeowner)
    if homeowner == 0 and rules["hard_agent"].get("is_by_homeowner_false"):
        hard.append("is_by_homeowner_false")
    elif homeowner is None:
        weight = rules["soft_agent"].get("is_by_homeowner_unknown_weight", 1)
        soft.append("is_by_homeowner_unknown")
        soft_score += weight

    calltracking = row.get("is_calltracking_enabled")
    if calltracking is None:
        calltracking = raw.get("isCalltrackingEnabled")
    calltracking = as_int01(calltracking)
    platform_calls = as_int01(row.get("phone_is_calltracking"))
    if platform_calls is None:
        platform_calls = as_int01(rec.get("phone_is_calltracking"))
    if calltracking == 1 and rules["hard_agent"].get("calltracking_enabled", True):
        requires = rules["hard_agent"].get(
            "calltracking_requires_platform_calls", True)
        if platform_calls == 1 or not requires:
            hard.append("calltracking_platform")
        else:
            weight = rules["soft_agent"].get(
                "calltracking_without_platform_calls_weight", 1)
            soft.append("calltracking_without_platform_calls")
            soft_score += weight

    # --- Текст объявления площадки: самоназванный агент (hard) и «агент
    # уже есть» (soft). Шаблоны фразовые, по полному тексту: по одному слову
    # собственника («без агентов», «услуги риэлтора не нужны») не отличить
    # от агента. Соцпосты живут по своим social-маркерам.
    text_rules = rules.get("text_agent") or {}
    if text_rules and rec.get("platform", True):
        text = match_text(raw.get("description")
                          or row.get("description_short") or "")
        hard += _text_hits(text_rules.get("self_identification"), text)
        has_agent = _text_group(rules, "owner_has_agent")
        for _ in _text_hits(has_agent, text):
            soft.append(has_agent["rule"])
            soft_score += has_agent.get("weight", 1)

    # --- Мягкие агентские сигналы ---
    phone = row.get("phone") or rec.get("phone")
    phone_count = phone_counts.get(phone_key(phone), 0) if phone else 0
    if phone_count >= rules["soft_agent"].get("phone_shared_min", 3):
        soft.append("phone_shared")
        soft_score += rules["soft_agent"].get("phone_shared_weight", 1)

    author = author_of(raw)
    author_data = author_stats.get(str(author)) if author else None
    if author_data:
        if (author_data["count"] >= rules["soft_agent"].get(
                "author_group_min", 5)
                or len(author_data["cities"]) >= rules["soft_agent"].get(
                    "author_group_cities_min", 3)):
            soft.append("author_group")
            soft_score += rules["soft_agent"].get("author_group_weight", 1)

    description = match_text(row.get("description_short")
                             or raw.get("description") or "")
    markers = [marker for marker in rules.get("description_markers", [])
               if marker.lower() in description]
    if len(markers) >= rules["soft_agent"].get("description_markers_min", 3):
        soft.append("description_markers")
        soft_score += rules["soft_agent"].get("description_markers_weight", 1)

    # Соцпост: маркеры из текста. Это подсказки, а не доказательство:
    # hard-признаки площадки всё равно сильнее, а «без комиссии» не
    # должно срабатывать как агентское «комиссия».
    social_rules = rules.get("social") or {}
    if raw.get("_social") or raw.get("_social_source"):
        social_text = match_text(raw.get("text") or raw.get("description")
                                 or description)
        owner_hits = [marker for marker in social_rules.get("owner_markers", [])
                      if marker.lower() in social_text]
        if owner_hits:
            owner.append("social_owner_markers")
        cleaned = social_text
        for phrase in ("без комиссии", "без агентов", "без риэлтора",
                       "без риелтора", "без посредников",
                       "комиссия не взимается", "агентов прошу",
                       "риэлторов прошу", "риелторов прошу"):
            cleaned = cleaned.replace(phrase, " ")
        agent_hits = [marker for marker in social_rules.get("agent_markers", [])
                      if marker.lower() in cleaned]
        if agent_hits:
            soft.append("social_agent_markers")
            soft_score += social_rules.get("agent_weight", 2)

    agent_risk = row.get("agent_risk")
    if agent_risk == 2:
        soft.append("agent_risk_2")
        soft_score += rules["soft_agent"].get("agent_risk_2_weight", 2)
    elif agent_risk == 1:
        soft.append("agent_risk_1")
        soft_score += rules["soft_agent"].get("agent_risk_1_weight", 1)

    # --- Сигналы собственника ---
    if homeowner == 1 and rules["owner_signals"].get("is_by_homeowner_true"):
        owner.append("is_by_homeowner_true")
    if as_int01(row.get("is_owner")) == 1 and \
            rules["owner_signals"].get("is_owner_true"):
        owner.append("is_owner_true")
    if _author_is_owner(row.get("author_type"), rules):
        owner.append("author_type_owner")

    # Память сильных признаков стоит на своём месте в порядке правил.
    hard = list(dict.fromkeys(hard))
    hard = ([name for name in known_hard if name in hard]
            + [name for name in hard if name not in known_hard])
    soft = list(dict.fromkeys(soft))
    owner = list(dict.fromkeys(owner))

    if hard:
        labels = hard[:]
        if owner and rules.get("hard_agent_overrides_owner", True):
            labels.append("hard_agent_override")
        return 2, "; ".join(labels), soft_score

    threshold = rules["soft_agent"].get("agent_threshold", 2)
    if soft_score >= threshold:
        labels = soft[:]
        if owner:
            labels.append("soft_agent_override")
        return 2, "; ".join(labels), soft_score

    if owner:
        return 1, "; ".join(owner), soft_score

    if soft:
        return -1, "soft_below_threshold: " + "; ".join(soft), soft_score
    return -1, "no_signals", soft_score


# --- Доказательства лота ----------------------------------------------------

def _merge_into(target, data):
    for key, value in (data or {}).items():
        if key not in target or target[key] in (None, "", [], {}):
            target[key] = value
        elif key in _STRONGER and value is _STRONGER[key] \
                and target[key] is not value:
            target[key] = value
        elif isinstance(target.get(key), dict) and isinstance(value, dict):
            _merge_into(target[key], value)


def evidence_items(source_rows, rec, default_source=None):
    """[(источник, оффер, текст)] — всё известное о лоте, по приоритету."""
    items = []
    for row in source_rows or []:
        try:
            data = json.loads(row["raw_json"] or "{}")
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        items.append((row["source"], data, row["description"]))
    offer = raw_of(rec or {})
    if offer:
        items.append(((rec or {}).get("source") or default_source or "json",
                      offer, (rec or {}).get("description")))
    items.sort(key=lambda item: SOURCE_PRIORITY.get(item[0], 99))
    return items


def merged_raw(items):
    """Оффер лота из всех доказательств. Тексты соцпостов — в raw['text']."""
    raw, social_texts = {}, []
    for source, data, description in items:
        _merge_into(raw, data)
        if source in SOCIAL_SOURCES:
            raw["_social"] = True
            raw["_social_source"] = source
            text = data.get("text") or description or ""
            if text:
                social_texts.append(text)
    if social_texts:
        raw["text"] = "\n".join(social_texts)
    return raw


def merged_row(listing, source_rows, rules, offer=None):
    """Колонки лота со всех источников: агентское побеждает собственническое.

    В author_type идут значения колонки, записи источников и верхнеуровневый
    userType оффера — ровно то, что json_to_db пишет в колонку. userType
    внутри user классификатор учитывает сам (user_type_agent).
    """
    row = dict(listing)
    offer = offer or {}

    author_types = [row.get("author_type"), offer.get("userType")]
    author_types += [item["author_type"] for item in source_rows]
    author_types = [item for item in author_types if item]
    agents = [item for item in author_types if _author_is_agent(item, rules)]
    owners = [item for item in author_types if _author_is_owner(item, rules)]
    if agents:
        row["author_type"] = agents[0]
    elif owners:
        row["author_type"] = owners[0]

    homeowners = [row.get("is_by_homeowner")]
    homeowners += [item["is_by_homeowner"] for item in source_rows]
    homeowners.append(offer.get("isByHomeowner"))
    if 0 in homeowners:
        row["is_by_homeowner"] = 0
    elif 1 in homeowners:
        row["is_by_homeowner"] = 1

    calltracking = [row.get("is_calltracking_enabled")]
    calltracking += [item["is_calltracking_enabled"] for item in source_rows]
    calltracking.append(offer.get("isCalltrackingEnabled"))
    if 1 in calltracking:
        row["is_calltracking_enabled"] = 1
    elif 0 in calltracking:
        row["is_calltracking_enabled"] = 0

    # Коллтрекинг — свойство карточки, а не выбранного телефона: даже если
    # при слиянии победил соцномер, факт приёма звонков через площадку
    # остаётся сильным агентским сигналом.
    platform_calls = [row.get("phone_is_calltracking")]
    platform_calls += [item["phone_is_calltracking"] for item in source_rows]
    if 1 in platform_calls:
        row["phone_is_calltracking"] = 1

    risks = [value for value in
             ([row.get("agent_risk")]
              + [item["agent_risk"] for item in source_rows])
             if value is not None]
    if risks:
        row["agent_risk"] = max(risks)
    return row


def verdict_for(listing, source_rows, rec, rules, phone_counts, author_stats):
    """(verdict, 'правила') по всем доказательствам лота.

    Одна функция для полного прогона и для пересчёта одного лота при
    слиянии: иначе вердикт зависел бы от того, каким путём лот пересчитали.
    """
    rec = dict(rec or {})
    offer = raw_of(rec)
    row = merged_row(listing, source_rows or [], rules, offer)
    items = evidence_items(
        source_rows, rec, default_source=listing.get("source"))
    rec["raw"] = merged_raw(items)
    # Есть доказательство с площадки — текстовые правила объявления уместны.
    rec["platform"] = any(source not in SOCIAL_SOURCES
                          for source, _, _ in items)
    return classify(row, rec, rules, phone_counts, author_stats)[:2]


def source_rows_of(conn, listing_id=None, ids=None):
    """Сырые записи, слитые в лоты: {listing_id: [raw_listings, ...]}.

    ids — только для этих лотов: полный JOIN держит в памяти все сырые
    офферы базы, быстрому входу горячего города нужны единицы."""
    conn.row_factory = sqlite3.Row
    sources = defaultdict(list)
    sql = ("SELECT ls.listing_id, rl.* FROM listing_sources ls "
           "JOIN raw_listings rl ON rl.source=ls.source "
           " AND rl.source_id=ls.source_id")
    params = ()
    if listing_id:
        sql += " WHERE ls.listing_id=?"
        params = (listing_id,)
    elif ids:
        sql += " WHERE ls.listing_id IN (%s)" % ",".join("?" * len(ids))
        params = list(ids)
    for row in conn.execute(sql, params):
        sources[row["listing_id"]].append(row)
    return sources


def listing_verdict(conn, listing_id, rules, phone_counts, author_stats,
                    by_url=None):
    """Пересчитать один лот и записать вердикт.

    -> (verdict, 'правила'); (None, None), если лота нет.
    """
    conn.row_factory = sqlite3.Row
    listing = conn.execute("SELECT * FROM listings WHERE url=?",
                           (listing_id,)).fetchone()
    if not listing:
        return None, None
    verdict, rule_text = verdict_for(
        dict(listing), source_rows_of(conn, listing_id).get(listing_id, []),
        by_url.get(listing_id, {}) if by_url else {},
        rules, phone_counts, author_stats)
    conn.execute(
        "UPDATE listings SET verdict=?, verdict_rules=? WHERE url=?",
        (verdict, rule_text, listing_id))
    return verdict, rule_text


# --- Прогон -----------------------------------------------------------------

def run(conn, listings, apply=False, limit=0, city=None, rules=None,
        only_null=False, only_urls=None):
    """Пересчёт вердиктов строк таблицы listings.

    only_urls — пересчитать только строки с этими адресами (быстрый вход
    горячего города: новые лоты пишутся в базу до конца цикла). Статистика
    авторов всё равно считается по всем переданным записям, поэтому вердикт
    нового лота тот же, что даст полная конвертация в конце цикла. Пустой
    список — ни одной строки.
    """
    rules = rules or load_rules()
    by_url = {}
    for lid, rec in (listings or {}).items():
        by_url[listing_url(lid, rec)] = rec
    author_stats = build_author_stats(listings or {})
    phone_counts = build_phone_counts(conn)
    sources = source_rows_of(conn) if only_urls is None else (
        source_rows_of(conn, ids=only_urls) if only_urls else {})

    sql = ("SELECT url, city, source, author_type, is_owner, agent_risk, "
           "is_by_homeowner, is_calltracking_enabled, phone, "
           "phone_is_calltracking, description_short, title, "
           "verdict, verdict_rules "
           "FROM listings")
    params = []
    where = []
    if city:
        where.append("city = ?")
        params.append(city)
    if only_null:
        where.append("verdict IS NULL")
    if only_urls is not None:
        if not only_urls:
            where.append("0")
        else:
            where.append("url IN (%s)" % ",".join("?" * len(only_urls)))
            params += list(only_urls)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY url"

    conn.row_factory = sqlite3.Row
    stats = {
        "total": 0,
        "updated": 0,
        "verdicts": Counter({-1: 0, 1: 0, 2: 0}),
        "rules": Counter(),
        "by_city": {},
        # Что изменится/изменилось: "1->2" и т.п. Для отчётов до-после.
        "changes": Counter(),
    }
    processed = 0
    for raw_row in conn.execute(sql, params):
        row = dict(raw_row)
        if limit and processed >= limit:
            break
        verdict, rule_text = verdict_for(
            row, sources.get(row["url"], []), by_url.get(row["url"]),
            rules, phone_counts, author_stats)

        stats["total"] += 1
        stats["verdicts"][verdict] += 1
        for name in rule_text.split("; "):
            if name:
                stats["rules"][name] += 1
        city_name = row.get("city") or "—"
        city_counts = stats["by_city"].setdefault(
            city_name, Counter({-1: 0, 1: 0, 2: 0}))
        city_counts[verdict] += 1
        processed += 1

        if row.get("verdict") != verdict:
            stats["changes"]["%s->%s" % (row.get("verdict"), verdict)] += 1
        if apply and (row.get("verdict") != verdict
                      or row.get("verdict_rules") != rule_text):
            conn.execute(
                "UPDATE listings SET verdict=?, verdict_rules=? WHERE url=?",
                (verdict, rule_text, row["url"]))
            stats["updated"] += 1
            if stats["updated"] % 1000 == 0:
                conn.commit()

    if apply:
        conn.commit()
    return stats


def print_stats(stats, apply, city=None):
    mode = "ЗАПИСЬ" if apply else "DRY-RUN (ничего не записано)"
    print("[%s] город=%s, всего=%d, обновлено=%d" % (
        mode, city or "все", stats["total"], stats["updated"]))
    print("verdict: 1 (собственник)=%d, 2 (агент)=%d, -1 (не знаем)=%d" % (
        stats["verdicts"][1], stats["verdicts"][2], stats["verdicts"][-1]))
    if stats["changes"]:
        print("переходы вердикта: " + ", ".join(
            "%s=%d" % item for item in sorted(stats["changes"].items())))
    print("правила:")
    for name, number in stats["rules"].most_common(15):
        print("  %-38s %d" % (name, number))
    print("города (топ-15 по числу лотов):")
    cities = sorted(stats["by_city"].items(),
                    key=lambda item: sum(item[1].values()), reverse=True)
    for name, counts in cities[:15]:
        print("  %-28s 1=%d 2=%d -1=%d" % (
            name, counts[1], counts[2], counts[-1]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--rules", default=RULES_PATH)
    ap.add_argument("--apply", action="store_true",
                    help="записать verdict/verdict_rules (без флага — dry-run)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--city", default=None)
    ap.add_argument("--only-null", action="store_true",
                    help="только строки с verdict IS NULL (бэкфилл после сбора)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1
    if not os.path.exists(args.rules):
        print("[ОШИБКА] правила не найдены: %s" % args.rules)
        return 1

    rules = load_rules(args.rules)
    listings = load_listings(args.json)
    if not listings:
        print("[ВНИМАНИЕ] listings.json не найден/пуст: классифицирую по базе")

    conn = sqlite3.connect(args.db)
    try:
        db_schema.ensure(conn)
        stats = run(conn, listings, apply=args.apply, limit=args.limit,
                    city=args.city, rules=rules, only_null=args.only_null)
    finally:
        conn.close()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print_stats(stats, args.apply, args.city)
    return 0


if __name__ == "__main__":
    sys.exit(main())
