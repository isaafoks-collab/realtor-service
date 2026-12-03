# -*- coding: utf-8 -*-
"""Связка заявки собственника с лотом (план B, G2): по ссылке из заявки,
запас — кандидаты по городу/комнатам/прилегающей площади, признак
«собственник на связи» для Mini App. Запуск:
python -m unittest test_lead_link
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import lead_link
import warm_leads

CIAN = "https://www.cian.ru/sale/flat/%s/"
YANDEX = "https://realty.yandex.ru/offer/%s/"


class Base(unittest.TestCase):
    LOTS = (
        # url, город, комнаты, площадь, цена, verdict
        (CIAN % 111, "Одинцово", "2", 54.0, 6_500_000, 1),
        (YANDEX % "7209998588639391466", "Одинцово", "2", 53.5, 7_000_000, -1),
        (CIAN % 333, "Одинцово", "2", 60.0, 5_000_000, 1),
        (CIAN % 444, "Москва", "2", 54.0, 12_000_000, 1),
        (CIAN % 555, "Одинцово", "3", 54.0, 7_500_000, 1),
        (CIAN % 666, "Одинцово", "2", 54.0, 6_000_000, 2),
        (CIAN % 777, "одинцово", "2", 54.0, 6_800_000, 1),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lead_link_")
        cls.listings = os.path.join(cls.tmp, "listings.db")
        cls.leads = os.path.join(cls.tmp, "warm_leads.db")
        # журнал запросов заявок — тоже во временную папку
        cls.old_request_log = warm_leads.REQUEST_LOG_PATH
        warm_leads.REQUEST_LOG_PATH = os.path.join(cls.tmp, "leads_requests.txt")
        conn = sqlite3.connect(cls.listings)
        db_schema.ensure(conn)
        for url, city, rooms, area, price, verdict in cls.LOTS:
            conn.execute(
                "INSERT INTO listings (url, city, rooms, total_area, price, verdict, "
                "verdict_rules, address) VALUES (?,?,?,?,?,?,?,?)",
                (url, city, rooms, area, price, verdict, "x",
                 "ул. Ленина, %s" % url.rstrip("/").rsplit("/", 1)[-1]))
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        warm_leads.REQUEST_LOG_PATH = cls.old_request_log
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def conn(self):
        conn = sqlite3.connect(self.listings)
        self.addCleanup(conn.close)
        return conn


class LinkByRefTest(Base):
    def test_url_id_and_utm_variants(self):
        conn = self.conn()
        for ref, expected in (
                (CIAN % 111, CIAN % 111),
                ((CIAN % 111) + "?utm_source=chat#x", CIAN % 111),
                ("  111  ", CIAN % 111),
                (YANDEX % "7209998588639391466", YANDEX % "7209998588639391466"),
                ("https://www.cian.ru/sale/flat/999/", None),
                ("моя квартира", None), ("", None), (None, None)):
            self.assertEqual(lead_link.link_by_ref(conn, ref), expected, ref)

    def test_ambiguous_id_is_not_guessed(self):
        conn = self.conn()
        for suffix in ("a/42", "b/42"):
            conn.execute("INSERT INTO listings (url, verdict) VALUES (?, 1)",
                         ("https://%s.example/x/" % suffix,))
        conn.commit()
        self.assertIsNone(lead_link.link_by_ref(conn, "42"))


class CandidatesTest(Base):
    def urls(self, city, rooms, area):
        conn = self.conn()
        return [lot["url"] for lot in
                lead_link.candidates(conn, city, rooms, area)]

    def test_same_city_rooms_area_first(self):
        # в пределах ±1 м² — первыми, затем ближайшие по площади; агент (666),
        # Москва (444) и 3-комн. (555) не попадают
        self.assertEqual(self.urls("Одинцово", "2", 54), [
            CIAN % 111, CIAN % 777, YANDEX % "7209998588639391466", CIAN % 333])

    def test_city_is_case_insensitive(self):
        self.assertEqual(self.urls("ОДИНЦОВО", "2", 54),
                         self.urls("Одинцово", "2", 54))

    def test_rooms_filter_only_for_digits(self):
        # «Студия», «4+» и пусто — без фильтра по комнатам
        self.assertIn(CIAN % 555, self.urls("Одинцово", "Студия", 54))
        self.assertIn(CIAN % 555, self.urls("Одинцово", "", None))
        self.assertNotIn(CIAN % 555, self.urls("Одинцово", "2", 54))

    def test_no_area_no_rooms_still_finds_lots(self):
        got = self.urls("Одинцово", "", "")
        self.assertEqual(len(got), 5)
        self.assertNotIn(CIAN % 666, got)

    def test_unknown_or_empty_city(self):
        self.assertEqual(self.urls("Тула", "2", 54), [])
        self.assertEqual(self.urls(None, "2", 54), [])

    def test_limit(self):
        conn = self.conn()
        self.assertEqual(len(lead_link.candidates(conn, "Одинцово", "2", 54, limit=2)), 2)


class OnConnectionTest(Base):
    def save(self, user, lot_url=None, phone="+79161234567", status="new"):
        res, lead_id = warm_leads.save_lead(user, {
            "city": "Одинцово", "contact_phone": phone, "contact_via": "telegram",
            "consent_at": "2026-12-03T06:30:00+03:00" if phone else None},
            db_path=self.leads, request_log=os.path.join(self.tmp, "req.txt"))
        self.assertEqual(res, "new")
        if lot_url:
            warm_leads.link_lead(lead_id, user, lot_url, "pick", db_path=self.leads)
        if status != "new":
            warm_leads.set_status(lead_id, status, db_path=self.leads)
        return lead_id

    def test_only_linked_leads_with_phone_count(self):
        self.save(701, CIAN % 111)
        self.save(702, CIAN % 333, phone=None)       # без телефона
        self.save(703, CIAN % 444, status="agent")   # «агент» — контакт выключен
        newer = self.save(704, CIAN % 111)           # две заявки на один лот
        info = {"lead_id": newer, "phone": "+79161234567", "status": "new"}
        self.assertEqual(lead_link.linked_leads(self.leads), {CIAN % 111: info})
        self.assertEqual(lead_link.on_connection(
            self.leads, [CIAN % 111, CIAN % 333, CIAN % 444, CIAN % 555]),
            {CIAN % 111: info})
        self.assertEqual(lead_link.on_connection(self.leads, []), {})

    def test_missing_or_old_leads_db(self):
        self.assertEqual(
            lead_link.linked_leads(os.path.join(self.tmp, "nope.db")), {})
        old = os.path.join(self.tmp, "old_leads.db")
        old_conn = sqlite3.connect(old)
        old_conn.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, user_id INTEGER)")
        old_conn.commit()
        old_conn.close()
        self.assertEqual(lead_link.linked_leads(old), {})
        self.assertEqual(lead_link.on_connection(None, [CIAN % 111]), {})
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nope.db")))

    def test_read_is_read_only_and_works_with_cyrillic_path(self):
        dir_path = os.path.join(self.tmp, "заявки")
        os.makedirs(dir_path)
        leads = os.path.join(dir_path, "warm_leads.db")
        lead_id = warm_leads.save_lead(705, {
            "city": "Одинцово", "contact_phone": "+79161234567",
            "contact_via": "typed", "consent_at": "2026-12-03T06:30:00+03:00"},
            db_path=leads, request_log=os.path.join(self.tmp, "req.txt"))[1]
        warm_leads.link_lead(lead_id, 705, CIAN % 111, "ref", db_path=leads)
        self.assertEqual(lead_link.linked_leads(leads)[CIAN % 111]["lead_id"], lead_id)
        self.assertEqual(os.listdir(dir_path), ["warm_leads.db"])

    def test_contact_allowed_by_verdict(self):
        lead = {"lead_id": 1, "phone": "+79161234567", "status": "new"}
        self.assertTrue(lead_link.contact_allowed(1, lead))
        self.assertTrue(lead_link.contact_allowed(-1, lead))
        self.assertFalse(lead_link.contact_allowed(2, lead))
        self.assertFalse(lead_link.contact_allowed(1, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
