# -*- coding: utf-8 -*-
"""Фаза 3: потребители вердикта отдают риэлтору только собственников.

До фазы бот, дайджест, очередь уведомлений и витрина выбирали по is_owner=1.
Инцидент 01.12.2026: в подборке бота было 1479 агентов (verdict=2) с ценой,
дайджест за сутки нёс 55 агентов. Теперь все берут OWNER_SQL = «verdict = 1».

Запуск: python -m unittest test_verdict_consumers -v
"""
import datetime
import os
import shutil
import sqlite3
import tempfile
import unittest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-NOT-A-REAL-TOKEN")

import db_schema
import runner
import vitrina_gen
import webapp
from daily_digest import select_new
import bot

COLUMNS = ("url", "city", "region", "title", "price", "rooms", "area",
           "is_owner", "verdict", "verdict_rules", "sent_at", "detected_at")


def lot(url, verdict, is_owner=None, city="Одинцово", region="МО",
        price=7_900_000, hours_ago=1, **extra):
    now = datetime.datetime.now(datetime.timezone.utc)
    detected = (now - datetime.timedelta(hours=hours_ago)).isoformat()
    row = {
        "url": url, "city": city, "region": region, "title": "т",
        "price": price, "rooms": "2", "area": 54.0,
        "is_owner": (1 if verdict == 1 else 0) if is_owner is None else is_owner,
        "verdict": verdict, "verdict_rules": "x", "sent_at": None,
        "detected_at": detected,
    }
    row.update(extra)
    return row


def insert(conn, rows):
    for row in rows:
        conn.execute(
            "INSERT INTO listings (%s) VALUES (%s)" % (
                ", ".join(row), ", ".join("?" * len(row))),
            tuple(row.values()))
    conn.commit()


class ConsumerCase(unittest.TestCase):
    """Общая база: три лота с одинаковой ценой и «свежестью»."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="f3_consumers_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        db_schema.ensure(self.conn)
        # Агент, помеченный площадкой как «собственник» — тот самый инцидент.
        self.agent = lot("https://cian.ru/sale/flat/agent/", 2, is_owner=1,
                         city="Домодедово")
        self.owner = lot("https://cian.ru/sale/flat/owner/", 1, city="Домодедово")
        self.unknown = lot("https://cian.ru/sale/flat/unknown/", -1,
                           city="Домодедово")
        insert(self.conn, [self.agent, self.owner, self.unknown])
        self.since = (datetime.datetime.now(datetime.timezone.utc)
                      - datetime.timedelta(hours=24)).isoformat()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def urls(self, sql, args=()):
        return sorted(row[0] for row in self.conn.execute(sql, args))


class DigestCase(ConsumerCase):
    def test_digest_takes_only_confirmed_owners(self):
        rows, total = select_new(self.conn, self.since)
        self.assertEqual([row[0] for row in rows], [self.owner["url"]])
        self.assertEqual(total, 1)

    def test_digest_does_not_depend_on_is_owner_flag(self):
        # Согласованный собственник без is_owner (метка потерялась) — входит.
        insert(self.conn, [lot("https://cian.ru/sale/flat/owner2/", 1,
                               is_owner=0)])
        rows, total = select_new(self.conn, self.since)
        self.assertEqual(total, 2)
        self.assertNotIn(self.agent["url"], [row[0] for row in rows])


class QueueCase(ConsumerCase):
    def test_queue_skips_agents_and_unknown(self):
        queued = runner.queue_new_owners(self.db, since_iso=self.since)
        self.assertEqual(sorted(row[0] for row in queued), [self.owner["url"]])
        pending = [row[1] for row in db_schema.pending(self.conn)]
        self.assertEqual(pending, [self.owner["url"]])


class BotCase(ConsumerCase):
    def setUp(self):
        super().setUp()
        self.old_db = bot.DB
        bot.DB = self.db

    def tearDown(self):
        bot.DB = self.old_db
        super().tearDown()

    def test_podbor_query_is_verdict_based(self):
        sql, args = bot.podbor_query({"rooms": "2"}, 30)
        self.assertIn("verdict = 1", sql)
        self.assertNotIn("is_owner", sql)
        urls = self.urls(sql, args)
        self.assertEqual(urls, [self.owner["url"]])

    def test_podbor_city_filter_keeps_owner_clause(self):
        sql, args = bot.podbor_query({"city": "Домодедово"}, 3)
        urls = self.urls(sql, args)
        self.assertEqual(urls, [self.owner["url"]])
        self.assertNotIn(self.agent["url"], urls)

    def test_regions_and_cities_count_owners_only(self):
        insert(self.conn, [lot("https://cian.ru/sale/flat/agent2/", 2,
                               is_owner=1, city="Ступино", region="МО2")])
        self.assertEqual(bot.regions_from_db(), ["МО"])
        self.assertEqual(bot.cities_in_region("МО"), ["Домодедово"])
        self.assertEqual(bot.cities_in_region("МО2"), [])


class VitrinaCase(ConsumerCase):
    def test_showcase_owners_are_verdict_one(self):
        owners, agents = vitrina_gen.pick_lots(self.conn)
        self.assertEqual([row[0] for row in owners], [self.owner["url"]])
        # Агенты в своём блоке — тоже по вердикту, «не знаем» не показываем.
        self.assertEqual([row[0] for row in agents], [self.agent["url"]])

    def test_showcase_fails_closed_without_verdict_column(self):
        legacy = os.path.join(self.tmp, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE listings (url TEXT PRIMARY KEY, "
                     "price INTEGER, is_owner INTEGER, detected_at TEXT)")
        conn.execute("INSERT INTO listings VALUES ('https://x/1', 100, 1, 't')")
        conn.commit()
        try:
            owners, agents = vitrina_gen.pick_lots(conn)
        finally:
            conn.close()
        self.assertEqual((owners, agents), ([], []))

    def test_showcase_card_uses_photo_url_not_source(self):
        insert(self.conn, [dict(lot("https://cian.ru/sale/flat/photo/", 1),
                                source="cian",
                                photo_url="https://img.example/1.jpg")])
        owners, _ = vitrina_gen.pick_lots(self.conn)
        card = vitrina_gen.make_card(owners[0])
        self.assertIn('src="https://img.example/1.jpg"', card)
        self.assertNotIn('src="cian"', card)

    def test_showcase_main_writes_file(self):
        out = os.path.join(self.tmp, "index.html")
        code = vitrina_gen.main(["--db", self.db, "--out", out])
        self.assertEqual(code, 0)
        with open(out, encoding="utf-8") as handle:
            page = handle.read()
        head, agents_block = page.split("Через агентов")
        self.assertIn(self.owner["url"], head)
        self.assertNotIn(self.agent["url"], head)
        self.assertIn(self.agent["url"], agents_block)
        self.assertNotIn(self.unknown["url"], page)


class SearchCase(ConsumerCase):
    def test_search_shows_owner_only(self):
        result = webapp.search(self.db, city="Домодедово", limit=10)
        self.assertEqual([item["url"] for item in result["items"]],
                         [self.owner["url"]])

    def test_owner_sql_is_single_source(self):
        self.assertEqual(webapp.OWNER_SQL, "verdict = 1")
        self.assertEqual(bot.OWNER_SQL, webapp.OWNER_SQL)
        self.assertEqual(runner.OWNER_SQL, webapp.OWNER_SQL)


def _fake_message():
    chat = type("Chat", (), {"id": 1})()
    return type("Message", (), {"chat": chat})()


class TariffTextCase(unittest.TestCase):
    """Тарифы и FAQ не обещают контакт собственника: его в системе нет
    (задача B, 02.12.2026). Обещание было бы недостоверной рекламой."""

    def _sent(self, show):
        texts = []
        original = bot.bot.send_message
        bot.bot.send_message = lambda chat_id, text, **kw: texts.append(text)
        try:
            show(_fake_message())
        finally:
            bot.bot.send_message = original
        return "\n".join(texts)

    def test_tariffs_do_not_promise_owner_contact(self):
        text = self._sent(bot.show_tarify)
        self.assertNotIn("контакт", text.lower())
        self.assertNotIn("Лиды", text)
        self.assertIn("Подборки", text)

    def test_faq_explains_how_to_reach_the_owner(self):
        text = self._sent(bot.show_faq)
        self.assertIn("ссылка на объявление", text)
        self.assertNotIn("Контакты владельца", text)
        self.assertNotIn("лиду", text.lower())


if __name__ == "__main__":
    unittest.main()
