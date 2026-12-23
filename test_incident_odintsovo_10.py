# -*- coding: utf-8 -*-
"""Регресс инцидента Одинцово: 10 лотов «страж» должны получить verdict=2.

Фикстура `fixtures/odintsovo_incident_10.json` снята с реальных записей
`listings.db` + `data/listings.json` (30.11.2026). Причина инцидента:
owner_check v1.1 не читал `user.isAgent` / `user.userType`, поэтому все
10 агентских лотов имели `agent_risk=0` (выглядели «чистыми»).

Тест офлайн и не зависит от живой базы. Запуск:
    python -m unittest test_incident_odintsovo_10 -v
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import owner_classifier

FIXTURE = os.path.join(HERE, "fixtures", "odintsovo_incident_10.json")


def load_fixture():
    with open(FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


def rec_of(item):
    return {"city": item["city"], "url": item["url"], "raw": item["raw"]}


class TestIncidentOdintsovo10(unittest.TestCase):
    """Все 10 лотов инцидента — агентские, несмотря на agent_risk=0."""

    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()
        cls.lots = load_fixture()
        cls.tmp = tempfile.mkdtemp(prefix="odintsovo_incident_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        conn = sqlite3.connect(cls.db)
        db_schema.ensure(conn)
        for item in cls.lots:
            conn.execute(
                "INSERT INTO listings (url, city, price, rooms, author_type, "
                "is_owner, agent_risk, is_by_homeowner, "
                "is_calltracking_enabled, phone, phone_is_calltracking, "
                "description_short, title) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item["url"], item["city"], item["price"], item["rooms"],
                 item["author_type"], item["is_owner"], item["agent_risk"],
                 item["is_by_homeowner"], item["is_calltracking_enabled"],
                 item["phone"], item["phone_is_calltracking"],
                 item["description_short"], None))
        conn.commit()
        cls.listings = {item["id"]: rec_of(item) for item in cls.lots}
        cls.stats = owner_classifier.run(
            conn, cls.listings, apply=True, rules=cls.rules)
        cls.rows = {
            row[0]: {"verdict": row[1], "verdict_rules": row[2]}
            for row in conn.execute(
                "SELECT url, verdict, verdict_rules FROM listings")}
        conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_fixture_is_the_real_incident(self):
        self.assertEqual(len(self.lots), 10)
        self.assertEqual(len({item["id"] for item in self.lots}), 10)
        for item in self.lots:
            self.assertEqual(item["agent_risk"], 0,
                             "инцидент: старый фильтр считал лот чистым")
            self.assertEqual(item["is_calltracking_enabled"], 1)
            self.assertEqual(item["phone_is_calltracking"], 1)

    def test_all_ten_become_agents(self):
        self.assertEqual(self.stats["verdicts"][2], 10)
        for item in self.lots:
            row = self.rows[item["url"]]
            self.assertEqual(row["verdict"], 2,
                             "%s остался %s" % (item["id"], row["verdict"]))
            self.assertTrue(row["verdict_rules"])

    def test_second_apply_is_noop(self):
        conn = sqlite3.connect(self.db)
        try:
            stats = owner_classifier.run(
                conn, self.listings, apply=True, rules=self.rules)
        finally:
            conn.close()
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["verdicts"][2], 10)

    def test_triggered_rules_are_agent_rules(self):
        # 23.12.2026 (решение мастера): realtor_not_commerce — тип частных
        # собственников ЦИАН, коллтрекинг — не агентский сигнал. Десятка
        # остаётся агентами по флагам площадки: isAgent=true или
        # isByHomeowner=false (у всех десяти есть хотя бы один).
        for item in self.lots:
            rules = self.rows[item["url"]]["verdict_rules"]
            self.assertTrue(
                "user_is_agent" in rules or "is_by_homeowner_false" in rules,
                "%s: %s" % (item["id"], rules))
            self.assertNotIn("calltracking_platform", rules, item["id"])
        # Двое без isAgent=true — агенты потому, что ЦИАН не считает их
        # собственниками (isByHomeowner=false), а не по типу автора.
        for lid in ("336755425", "336083750"):
            item = next(entry for entry in self.lots if entry["id"] == lid)
            rules = self.rows[item["url"]]["verdict_rules"]
            self.assertIn("is_by_homeowner_false", rules)
            self.assertNotIn("user_is_agent", rules)
            self.assertNotIn("user_type_agent", rules)


class TestVerdictSemantics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()
        cls.empty_counts = {}

    def classify(self, row, raw=None):
        return owner_classifier.classify(
            row, {"raw": raw or {}}, self.rules, self.empty_counts, {})

    def test_clean_owner_is_one(self):
        verdict, rules, _ = self.classify({
            "author_type": "OWNER", "is_owner": 1,
            "is_by_homeowner": 1, "phone": None,
        }, {"isByHomeowner": True})
        self.assertEqual(verdict, 1)
        self.assertIn("is_by_homeowner_true", rules)

    def test_no_data_is_minus_one_not_junk(self):
        verdict, rules, _ = self.classify({}, {})
        self.assertEqual(verdict, -1)
        self.assertIn("is_by_homeowner_unknown", rules)

    def test_hard_agent_overrides_owner_flag(self):
        verdict, rules, _ = self.classify({
            "author_type": None, "is_by_homeowner": 1,
            "is_calltracking_enabled": None,
        }, {"isByHomeowner": True,
            "user": {"isAgent": True, "userType": "realtor_based"}})
        self.assertEqual(verdict, 2)
        self.assertIn("hard_agent_override", rules)

    def test_calltracking_alone_is_not_a_verdict(self):
        # Коллтрекинг площадки — не агентский сигнал вовсе (23.12.2026: ЦИАН
        # включает его и собственникам): ни hard, ни soft-веса. Явный
        # собственник с коллтрекингом — вердикт 1.
        verdict, rules, score = self.classify({
            "author_type": "OWNER", "is_owner": 1, "is_by_homeowner": 1,
            "is_calltracking_enabled": 1, "phone_is_calltracking": 1,
        }, {"isByHomeowner": True, "isCalltrackingEnabled": True})
        self.assertEqual(verdict, 1)
        self.assertEqual(score, 0)
        self.assertNotIn("calltracking_platform", rules)
        # Правило можно включить обратно одним флагом в owner_rules.json —
        # тогда коллтрекинг с приёмом звонков через площадку снова hard.
        switched_on = dict(self.rules, hard_agent=dict(
            self.rules["hard_agent"], calltracking_enabled=True))
        verdict, rules, _ = owner_classifier.classify(
            {"author_type": "OWNER", "is_owner": 1, "is_by_homeowner": 1,
             "is_calltracking_enabled": 1, "phone_is_calltracking": 1},
            {"isByHomeowner": True, "isCalltrackingEnabled": True},
            switched_on, self.empty_counts, {})
        self.assertEqual(verdict, 2)
        self.assertIn("calltracking_platform", rules)

    def test_null_homeowner_is_not_explicit_false(self):
        verdict, rules, _ = self.classify({
            "is_by_homeowner": None,
        }, {"isByHomeowner": None})
        self.assertEqual(verdict, -1)
        self.assertNotIn("is_by_homeowner_false", rules)


if __name__ == "__main__":
    unittest.main()
