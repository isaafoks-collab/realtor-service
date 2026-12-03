# -*- coding: utf-8 -*-
"""Тёплые клиенты: согласие, карточка лида, дубли, обработан. Запуск:
python -m unittest test_warm_leads"""
import datetime
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import warm_leads


def msk(y=2026, m=11, d=6, hh=14, mm=30):
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime(y, m, d, hh, mm, tzinfo=tz)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class WarmLeadsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "warm_leads.db")
        self.log = os.path.join(self.tmp.name, "leads_log.txt")
        self.old_request_log = warm_leads.REQUEST_LOG_PATH
        warm_leads.REQUEST_LOG_PATH = os.path.join(self.tmp.name, "leads_requests.txt")
        self.lead = {
            "rooms": "2", "area": 54, "floor": "5/9", "city": "Одинцово",
            "price_wish": "7,2 млн", "deadline": "ближайшие 1–3 месяца",
            "username": "andrey", "now": msk(),
        }

    def tearDown(self):
        warm_leads.REQUEST_LOG_PATH = self.old_request_log
        self.tmp.cleanup()

    def test_save_then_card_matches_template(self):
        _, row = warm_leads.save_lead(101, self.lead, db_path=self.db)
        self.assertIsInstance(row, int)
        row, _ = warm_leads.get_lead(101, db_path=self.db)
        card = warm_leads.build_card(row, ref=self.lead["now"])
        self.assertEqual(card,
            "Собственник: согласен на звонок риэлтора\n"
            "Объект: 2-к, 54 м², 5/9, Одинцово\n"
            "Ожидаемая цена: 7,2 млн\n"
            "Срок: продам в ближайшие 1–3 месяца\n"
            "Готовность: сам нажал «нужна помощь» сегодня в 14:30")

    def test_dup_protection(self):
        warm_leads.save_lead(101, self.lead, db_path=self.db)
        res, _ = warm_leads.save_lead(101, self.lead, db_path=self.db)
        self.assertEqual(res, "exists")

    def test_mark_handled_and_new_lead_allowed(self):
        # Обработанная заявка не блокирует новую — но не раньше паузы
        # анти-спама (план B, G1).
        warm_leads.save_lead(101, self.lead, db_path=self.db)
        self.assertTrue(warm_leads.mark_handled(101, db_path=self.db))
        res, _ = warm_leads.save_lead(101, self.lead, db_path=self.db)
        self.assertEqual(res, "cooldown")
        later = dict(self.lead, now=msk() + datetime.timedelta(
            seconds=warm_leads.LEAD_COOLDOWN_SEC + 1))
        res, _ = warm_leads.save_lead(101, later, db_path=self.db)
        self.assertEqual(res, "new")

    def test_list_and_mark_by_id(self):
        warm_leads.save_lead(201, self.lead, db_path=self.db)
        warm_leads.save_lead(202, self.lead, db_path=self.db)
        rows = warm_leads.list_leads(db_path=self.db)
        self.assertEqual(len(rows), 2)
        self.assertTrue(warm_leads.mark_handled_id(rows[0][0], db_path=self.db))
        self.assertEqual(len(warm_leads.list_leads(db_path=self.db)), 1)

    def test_deliver_writes_log_and_calls_sender(self):
        warm_leads.save_lead(101, self.lead, db_path=self.db)
        _, card = warm_leads.get_lead(101, db_path=self.db)
        sent = []
        warm_leads.deliver(card, log_path=self.log,
                           send=sent.append)
        self.assertIn("5/9, Одинцово", open(self.log, encoding="utf-8").read())
        self.assertEqual(card, sent[0])

    def test_card_skips_missing_optional_fields(self):
        lead = {"rooms": "2", "city": "Одинцово", "username": "a",
                "deadline": "ближайшие 1–3 месяца", "now": msk()}
        warm_leads.save_lead(102, lead, db_path=self.db)
        _, card = warm_leads.get_lead(102, db_path=self.db)
        self.assertNotIn("м²", card)
        self.assertNotIn("Ожидаемая цена", card)
        self.assertIn("Объект: 2-к, Одинцово", card)

    def test_yesterday_wording(self):
        lead = dict(self.lead, now=msk(m=11, d=5))
        warm_leads.save_lead(103, lead, db_path=self.db)
        row, _ = warm_leads.get_lead(103, db_path=self.db)
        card = warm_leads.build_card(row, ref=msk(m=11, d=6))
        self.assertIn("вчера в 14:30", card)


class ContactLeadTest(unittest.TestCase):
    """План B, G1: заявка с телефоном — только с согласия собственника."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "warm_leads.db")
        self.log = os.path.join(self.tmp.name, "leads_log.txt")
        self.requests = os.path.join(self.tmp.name, "leads_requests.txt")
        self.lead = {
            "rooms": "2", "area": 54, "floor": "5/9", "city": "Одинцово",
            "deadline": "ближайшие 1–3 месяца", "username": "owner",
            "contact_phone": "+79161234567", "contact_via": "telegram",
            "consent_at": "2026-12-03T06:30:00+03:00",
            "address": "ул. Ленина, 5, кв. 12",
            "listing_ref": "https://www.cian.ru/sale/flat/111/",
            "now": msk(m=12, d=3, hh=6, mm=31),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, user, lead):
        return warm_leads.save_lead(user, lead, db_path=self.db,
                                    request_log=self.requests)

    def test_normalize_phone_variants(self):
        same = "+79161234567"
        for text in ("+7 (916) 123-45-67", "8 916 123-45-67", "89161234567",
                     "9161234567", "+7 916 123 45 67"):
            self.assertEqual(warm_leads.normalize_phone(text), same, text)
        for bad in ("", None, "нет", "12345", "+7 916 123-45-6", "8 916 12 345671"):
            self.assertIsNone(warm_leads.normalize_phone(bad), bad)

    def test_phone_without_consent_is_refused(self):
        lead = dict(self.lead, consent_at=None)
        with self.assertRaises(ValueError):
            self.save(301, lead)
        self.assertEqual(warm_leads.list_leads(db_path=self.db), [])
        self.assertIn("outcome=no_consent", read(self.requests))

    def test_card_shows_contact_and_consent(self):
        self.save(302, self.lead)
        _, card = warm_leads.get_lead(302, db_path=self.db)
        self.assertIn("Адрес: ул. Ленина, 5, кв. 12", card)
        self.assertIn("Объявление: https://www.cian.ru/sale/flat/111/", card)
        self.assertIn("Телефон: +7 916 123-45-67 — передал сам (кнопкой Telegram), "
                      "согласие 03.12 в 06:30", card)

    def test_typed_phone_wording(self):
        self.save(303, dict(self.lead, contact_via="typed"))
        _, card = warm_leads.get_lead(303, db_path=self.db)
        self.assertIn("передал сам (вручную)", card)

    def test_old_db_gets_contact_columns(self):
        old = sqlite3.connect(self.db)
        old.execute(
            "CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER NOT NULL, username TEXT, city TEXT, rooms TEXT, "
            "area REAL, floor TEXT, price_wish TEXT, deadline TEXT, "
            "status TEXT NOT NULL DEFAULT 'new', created_at TEXT NOT NULL)")
        old.execute("INSERT INTO leads (user_id, city, status, created_at) "
                    "VALUES (401, 'Одинцово', 'handled', '2026-11-01T10:00+03:00')")
        old.commit()
        old.close()
        res, _ = self.save(402, self.lead)
        self.assertEqual(res, "new")
        rows = warm_leads.list_leads(db_path=self.db)
        self.assertEqual(rows[0][11], "+79161234567")
        # строка, записанная старым кодом (без колонок контакта), строится верно
        handled = warm_leads.list_leads("handled", db_path=self.db)
        self.assertEqual(warm_leads.build_card(handled[0], ref=msk(m=12, d=3)),
                         "Собственник: согласен на звонок риэлтора\n"
                         "Объект: Одинцово\n"
                         "Готовность: сам нажал «нужна помощь» 01.11 в 10:00")

    def test_spam_threshold_per_window(self):
        gap = datetime.timedelta(seconds=warm_leads.LEAD_COOLDOWN_SEC + 1)
        for n in range(warm_leads.SPAM_THRESHOLD):
            self.assertEqual(self.save(501, self.lead)[0], "new")
            warm_leads.mark_handled(501, db_path=self.db)
            self.lead = dict(self.lead, now=self.lead["now"] + gap)
        res, lead_id = self.save(501, self.lead)
        self.assertEqual((res, lead_id), ("spam", None))
        # за пределами окна счётчик начинается заново
        fresh = dict(self.lead, now=self.lead["now"] + datetime.timedelta(
            seconds=warm_leads.SPAM_WINDOW_SEC + 60))
        self.assertEqual(self.save(501, fresh)[0], "new")

    def test_request_log_has_outcomes_and_no_phones(self):
        self.save(601, self.lead)
        self.save(601, self.lead)
        text = read(self.requests)
        self.assertIn("user=601 outcome=new lead=1", text)
        self.assertIn("user=601 outcome=exists lead=1", text)
        self.assertNotIn("9161234567", text)

    def test_view_is_logged(self):
        warm_leads.log_view(777, [1, 2], path=self.requests)
        text = read(self.requests)
        self.assertEqual(text.count("user=777 outcome=view"), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
