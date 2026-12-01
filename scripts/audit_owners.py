# -*- coding: utf-8 -*-
"""Adversarial-аудит выдачи: что на самом деле стоит за verdict=1.

    python scripts/audit_owners.py --city Одинцово --sample 20 --seed 20261201
    python scripts/audit_owners.py --city Одинцово --all
    python scripts/audit_owners.py --stale-check

По каждому лоту выводит сигналы площадки, текст, маркеры, число лотов у
телефона и автора — и свежий вердикт по текущим данным. Выборка
воспроизводима: кандидаты сортируются по url, дальше random.Random(seed).

Флаги (adversarial-проверки шире правил классификатора):
  STALE          свежий пересчёт даёт не 1 — вердикт протух;
  RAW_EMPTY      в listings.json только id: проверить isAgent/userType нечем;
  HAS_AGENT      в тексте «уже есть агент»;
  SELF_AGENT     автор называет себя агентом;
  HARD_LEAK      агентский сигнал площадки при verdict=1;
  PHONE_SHARED   телефон у >= soft_agent.phone_shared_min лотов;
  AUTHOR_GROUP   автор с >= soft_agent.author_group_min лотами.

Ничего не пишет. --stale-check проверяет все verdict=1 базы (не только город).
"""
import argparse
import os
import random
import sqlite3
import sys
from collections import Counter
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import owner_classifier
from contacts import listing_url
from enrich import raw_of

DEFAULT_DB = os.path.join(ROOT, "listings.db")
DEFAULT_JSON = os.path.join(ROOT, "data", "listings.json")

ROW_SQL = (
    "SELECT url, city, source, author_type, is_owner, agent_risk, "
    "is_by_homeowner, is_calltracking_enabled, phone, phone_is_calltracking, "
    "description_short, title, price, verdict, verdict_rules FROM listings "
    "WHERE verdict=1 {where} ORDER BY url")

# Слова, которые классификатор не считает, а adversarial-аудит обязан показать.
EXTRA_LEXICON = ("агент", "риэлтор", "риелтор", "комисси", "посредник",
                 "брокер", "сопровожд", "ипотек", "материнск", "военн",
                 "менеджер", "профессион", "опыт работы", "партнер",
                 "партнёр", "офис", "застройщик", "переуступ")


def yn(value, yes="1", no="0"):
    if value is None:
        return "NULL"
    return yes if value in (True, 1) else no


def clip(text, limit=300):
    return " ".join(str(text or "").split())[:limit]


def load(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def audit_row(conn, row, rec, rules, phone_counts, author_stats, sources):
    """Словарь с сигнатурами одного лота и списком флагов."""
    offer = raw_of(rec) if rec else {}
    user = offer.get("user") if isinstance(offer.get("user"), dict) else {}
    text = offer.get("description") or (rec or {}).get("description") \
        or row.get("description_short") or ""
    matched = owner_classifier.match_text(text)
    soft = rules["soft_agent"]
    social = rules.get("social") or {}

    markers = [marker for marker in rules.get("description_markers", [])
               if marker.lower() in matched]
    extra = sorted({word for word in EXTRA_LEXICON if word in matched})
    owner_hits = agent_hits = []
    if offer.get("_social") or offer.get("_social_source"):
        social_text = owner_classifier.match_text(offer.get("text") or text)
        owner_hits = [marker for marker in social.get("owner_markers", [])
                      if marker.lower() in social_text]
        cleaned = social_text
        for phrase in ("без комиссии", "без агентов", "без риэлтора",
                       "без риелтора", "без посредников",
                       "комиссия не взимается", "агентов прошу",
                       "риэлторов прошу", "риелторов прошу"):
            cleaned = cleaned.replace(phrase, " ")
        agent_hits = [marker for marker in social.get("agent_markers", [])
                      if marker.lower() in cleaned]

    phone = row["phone"]
    phone_lots = phone_counts.get(
        owner_classifier.phone_key(phone), 0) if phone else 0
    author = owner_classifier.author_of(offer)
    author_lots = author_stats[str(author)]["count"] if author else None

    fresh, fresh_rules = owner_classifier.verdict_for(
        dict(row), sources.get(row["url"], []), rec or {}, rules,
        phone_counts, author_stats)

    flags = []
    if fresh != 1:
        flags.append("STALE")
    if not offer or set(offer) <= {"id", "raw"}:
        flags.append("RAW_EMPTY")
    self_agent = owner_classifier._text_hits(
        owner_classifier._text_group(rules, "self_identification"), matched)
    has_agent = owner_classifier._text_hits(
        owner_classifier._text_group(rules, "owner_has_agent"), matched)
    if has_agent:
        flags.append("HAS_AGENT")
    if self_agent:
        flags.append("SELF_AGENT")
    if not flags and (user.get("isAgent") is True
                      or owner_classifier._user_type_is_agent(
                          user.get("userType"), rules)):
        flags.append("HARD_LEAK")
    if phone_lots >= soft.get("phone_shared_min", 3):
        flags.append("PHONE_SHARED")
    if (author_lots or 0) >= soft.get("author_group_min", 5):
        flags.append("AUTHOR_GROUP")

    return {
        "url": row["url"], "id": row["url"].rstrip("/").rsplit("/", 1)[-1],
        "source": row["source"], "price": row["price"],
        "in_search": row["price"] is not None,
        "isAgent": yn(user.get("isAgent")),
        "userType": offer.get("userType") or user.get("userType") or "NULL",
        "author_type": row["author_type"] or "NULL",
        "hb": yn(row["is_by_homeowner"]),
        "ct": yn(row["is_calltracking_enabled"]),
        "pct": yn(row["phone_is_calltracking"]),
        "description": clip(text),
        "desc_len": len(str(text or "")),
        "markers": markers, "extra": extra,
        "social": (owner_hits, agent_hits),
        "phone_lots": phone_lots, "author_lots": author_lots,
        "stored_rules": row["verdict_rules"], "fresh": fresh,
        "fresh_rules": fresh_rules, "flags": flags,
    }


def print_table(rows, title):
    print("\n### %s\n" % title)
    print("| # | id | ист. | в выдаче | user.isAgent | userType | author_type | "
          "is_by_homeowner | is_calltracking_enabled | phone_is_calltracking | "
          "флаги |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for number, item in enumerate(rows, 1):
        print("| %d | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            number, item["id"], item["source"],
            "да" if item["in_search"] else "нет (нет цены)", item["isAgent"],
            item["userType"], item["author_type"], item["hb"], item["ct"],
            item["pct"], ", ".join(item["flags"]) or "чистый"))


def print_text(rows):
    print("\n### Текст, маркеры, число лотов у телефона и автора\n")
    print("| # | описание (первые 300) | маркеры описания | соцмаркеры "
          "(собственник / агент) | доп. слова | лотов у телефона | "
          "лотов у автора | verdict_rules |")
    print("|---|---|---|---|---|---|---|---|")
    for number, item in enumerate(rows, 1):
        social = " / ".join(", ".join(part) or "—" for part in item["social"])
        print("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
            number, item["description"] or "—",
            ", ".join(item["markers"]) or "—",
            social if item["social"] != ([], []) else "— (площадка)",
            ", ".join(item["extra"]) or "—", item["phone_lots"],
            item["author_lots"] if item["author_lots"] is not None else "н/д",
            item["stored_rules"] or "—"))


def summary(rows):
    flags = Counter(flag for item in rows for flag in item["flags"])
    clean = sum(1 for item in rows if not item["flags"])
    return clean, flags


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--city", default="Одинцово")
    ap.add_argument("--sample", type=int, default=20)
    ap.add_argument("--seed", type=int, default=20261201)
    ap.add_argument("--all", action="store_true", help="без выборки")
    ap.add_argument("--stale-check", action="store_true",
                    help="все verdict=1 базы: свежий пересчёт против хранимого")
    args = ap.parse_args(argv)

    rules = owner_classifier.load_rules()
    listings = owner_classifier.load_listings(args.json)
    by_url = {listing_url(lid, rec): rec for lid, rec in listings.items()}
    conn = load(args.db)
    try:
        phone_counts = owner_classifier.build_phone_counts(conn)
        author_stats = owner_classifier.build_author_stats(listings)
        sources = owner_classifier.source_rows_of(conn)
        where, params = "", []
        if not args.stale_check:
            where, params = "AND city = ?", [args.city]
        candidates = [dict(row) for row in conn.execute(
            ROW_SQL.format(where=where), params)]
    finally:
        conn.close()

    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    if args.stale_check:
        rows = [audit_row(None, row, by_url.get(row["url"]), rules,
                          phone_counts, author_stats, sources)
                for row in candidates]
        stale = [item for item in rows if "STALE" in item["flags"]]
        print("[STALE-CHECK %s] verdict=1 в базе: %d; свежий пересчёт даёт "
              "не 1: %d; из них в выдаче (есть цена): %d" % (
                  stamp, len(rows), len(stale),
                  sum(1 for item in stale if item["in_search"])))
        print_table(stale, "Протухшие вердикты")
        return 0

    sample = candidates if args.all else random.Random(args.seed).sample(
        candidates, min(args.sample, len(candidates)))
    rows = [audit_row(None, row, by_url.get(row["url"]), rules,
                      phone_counts, author_stats, sources)
            for row in sample]
    clean, flags = summary(rows)
    print("[АУДИТ %s] база=%s, город=%s, verdict=1: %d; выборка: %d из %d, "
          "seed=%d%s" % (
              stamp, os.path.basename(args.db), args.city, len(candidates),
              len(rows), len(candidates), args.seed,
              " (вся выдача)" if args.all else ""))
    print("чистых по всем проверкам: %d из %d; флаги: %s" % (
        clean, len(rows), dict(flags) or "—"))
    print_table(rows, "Сигналы площадки")
    print_text(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
