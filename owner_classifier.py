# -*- coding: utf-8 -*-
"""Гильотина владельца: verdict 1/2/-1 по всем лотам.

Правила — в owner_rules.json, не в коде. Смысл:
  1  — собственник;
  2  — агент/агентство;
  -1 — недостаточно данных (честное «не знаем», не мусор).

Сильные (hard) агентские признаки — это ИЛИ:
  * user.isAgent = true;
  * userType / author_type агентский или застройщика;
  * isByHomeowner = false — только явный false (0), NULL сюда не входит;
  * isCalltrackingEnabled = true И phone_is_calltracking = 1
    (приём звонков через площадку).

Если hard-признак сработал, verdict=1 невозможен, даже когда стоит
isByHomeowner=true — это общее правило отсечения, а не точечный хак.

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
from collections import Counter

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import db_schema
from contacts import listing_url
from enrich import raw_of

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_JSON = os.path.join(ROOT, "data", "listings.json")
RULES_PATH = os.path.join(ROOT, "owner_rules.json")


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


# --- Правила ----------------------------------------------------------------

def _user_type_is_agent(user_type, rules):
    user_type = (user_type or "").strip().lower()
    if not user_type:
        return False
    allowed = {str(item).strip().lower()
               for item in rules["hard_agent"].get("user_types", [])}
    if user_type in allowed:
        return True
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
    """Один лот -> (verdict, 'правило; правило', soft_score)."""
    row = row or {}
    rec = rec or {}
    raw = raw_of(rec)
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}

    hard, soft, owner = [], [], []
    soft_score = 0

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

    description = (row.get("description_short")
                   or raw.get("description") or "").lower()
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
        social_text = str(raw.get("text") or raw.get("description")
                          or description or "").lower()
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

    hard = list(dict.fromkeys(hard))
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


# --- Прогон -----------------------------------------------------------------

def run(conn, listings, apply=False, limit=0, city=None, rules=None,
        only_null=False):
    rules = rules or load_rules()
    by_url = {}
    for lid, rec in (listings or {}).items():
        by_url[listing_url(lid, rec)] = rec
    author_stats = build_author_stats(listings or {})
    phone_counts = build_phone_counts(conn)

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
    }
    processed = 0
    for raw_row in conn.execute(sql, params):
        row = dict(raw_row)
        if limit and processed >= limit:
            break
        rec = by_url.get(row["url"], {})
        verdict, rule_text, _ = classify(
            row, rec, rules, phone_counts, author_stats)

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
    print_stats(stats, args.apply, args.city)
    return 0


if __name__ == "__main__":
    sys.exit(main())
