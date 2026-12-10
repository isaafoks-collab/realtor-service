# -*- coding: utf-8 -*-
"""Обратная связь со звонка: лот оказался агентом — исключить навсегда.

    python mark_call.py --url 336074082 --result agent              # что будет
    python mark_call.py --url 336074082 --result agent --apply      # записать
    python mark_call.py --url https://realty.yandex.ru/offer/123/ --result agent \\
        --apply --note "ответило агентство"

Что делает --result agent:
  * verdict=2, verdict_rules=human_marked_agent. Метка человека финальна:
    классификатор хранит её при любом пересчёте (owner_classifier);
  * лот сразу исчезает из /api/search — там только verdict=1, кэша нет;
  * инцидент пишется в source_health каждого источника лота: все слитые
    (listing_sources), а если их нет — источник строки.

Одна метка — один инцидент: повторная метка того же лота ничего не меняет.
Без --apply ничего не пишет: показывает, что изменится.
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import db_schema
import owner_classifier
from contacts import canonical_url

DEFAULT_DB = os.path.join(ROOT, "listings.db")
AGENT = "agent"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def resolve_listing(conn, ref):
    """URL или id лота -> url строки listings.

    Точное совпадение по url; иначе id ищем как последний сегмент пути
    (/sale/flat/<id>/, /offer/<id>/, t.me/<канал>/<id>). None — не найден;
    ValueError — id подходит нескольким лотам.
    """
    # адрес объявления ЦИАН приводит к одному виду: ссылка из карточки
    # площадки несёт поддомен города и параметр поиска (?context=…)
    ref = canonical_url((ref or "").strip())
    if not ref:
        return None
    row = conn.execute("SELECT url FROM listings WHERE url=?",
                       (ref,)).fetchone()
    if row:
        return row[0]
    ident = ref.rstrip("/").rsplit("/", 1)[-1].replace("_", r"\_")
    rows = [item[0] for item in conn.execute(
        "SELECT url FROM listings WHERE url LIKE ? ESCAPE '\\' "
        "OR url LIKE ? ESCAPE '\\' ORDER BY url",
        ("%/" + ident + "/%", "%/" + ident))]
    if not rows:
        return None
    if len(rows) > 1:
        raise ValueError("id подходит нескольким лотам:\n  " + "\n  ".join(rows))
    return rows[0]


def sources_of(conn, listing_id):
    """Источники лота: все слитые (listing_sources), иначе — источник строки."""
    merged = [row[0] for row in conn.execute(
        "SELECT source FROM listing_sources WHERE listing_id=? ORDER BY source",
        (listing_id,))]
    if merged:
        return merged
    row = conn.execute("SELECT source FROM listings WHERE url=?",
                       (listing_id,)).fetchone()
    return [row[0]] if row and row[0] else []


def mark_call(conn, ref, result=AGENT, note=None, apply=False, marked_at=None,
              rules=None):
    """Пометить лот после звонка.

    -> dict: url, found, before, after, sources, changed. Сухой прогон
    (apply=False) считает то же самое, но ничего не пишет.
    """
    if result != AGENT:
        raise ValueError("mark_call: результат %r не поддержан "
                         "(только agent)" % result)
    rules = rules or owner_classifier.load_rules()
    rule = rules["hard_agent"].get("human_mark_rule")
    if not rule:
        raise ValueError("owner_rules.json: нет hard_agent.human_mark_rule")

    listing_id = resolve_listing(conn, ref)
    outcome = {"ref": ref, "url": listing_id, "found": listing_id is not None,
               "changed": False, "rule": rule, "sources": [],
               "before": None, "after": None}
    if not listing_id:
        return outcome

    row = conn.execute(
        "SELECT verdict, verdict_rules FROM listings WHERE url=?",
        (listing_id,)).fetchone()
    before = {"verdict": row[0], "verdict_rules": row[1]}
    outcome["before"] = before
    outcome["sources"] = sources_of(conn, listing_id)
    if owner_classifier.human_marked(row[1], rules):
        # Уже помечен человеком: одна метка — один инцидент.
        outcome["after"] = dict(before)
        return outcome
    outcome["after"] = {"verdict": 2, "verdict_rules": rule}
    if not apply:
        return outcome

    conn.execute("UPDATE listings SET verdict=2, verdict_rules=? WHERE url=?",
                 (rule, listing_id))
    text = "%s %s%s; было: verdict=%s (%s)" % (
        rule, listing_id, " — %s" % note if note else "",
        before["verdict"], before["verdict_rules"] or "—")
    for source in outcome["sources"]:
        db_schema.record_incident(conn, source, text,
                                  marked_at or now_iso())
    conn.commit()
    outcome["changed"] = True
    return outcome


def print_outcome(outcome, apply):
    if not outcome["found"]:
        print("[НЕ НАЙДЕН] лот: %s" % outcome["ref"])
        return
    before, after = outcome["before"], outcome["after"]
    print("ЛОТ: %s" % outcome["url"])
    print("было:   verdict=%s (%s)" % (
        before["verdict"], before["verdict_rules"] or "—"))
    print("станет: verdict=%s (%s)" % (
        after["verdict"], after["verdict_rules"] or "—"))
    sources = ", ".join(outcome["sources"]) or "—"
    print("источники: %s -> инцидент в source_health каждому" % sources)
    if not outcome["changed"] and owner_classifier.human_marked(
            before["verdict_rules"], {"hard_agent": {
                "human_mark_rule": outcome["rule"]}}):
        print("уже помечен человеком: ничего не меняется")
        return
    print("режим: %s" % ("ЗАПИСЬ В БАЗУ" if apply
                        else "DRY-RUN (ничего не записано; добавьте --apply)"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--url", required=True, help="URL лота или его id")
    ap.add_argument("--result", choices=[AGENT], required=True)
    ap.add_argument("--note", default=None, help="что сказали на звонке")
    ap.add_argument("--apply", action="store_true",
                    help="записать (без флага — только показать)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("[ОШИБКА] база не найдена: %s" % args.db)
        return 1
    conn = sqlite3.connect(args.db, timeout=30)
    try:
        db_schema.ensure(conn)
        outcome = mark_call(conn, args.url, args.result, args.note,
                            args.apply)
    except ValueError as error:
        print("[ОШИБКА] %s" % error)
        return 1
    finally:
        conn.close()
    print_outcome(outcome, args.apply)
    return 0 if outcome["found"] else 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
