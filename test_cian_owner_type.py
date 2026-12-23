# -*- coding: utf-8 -*-
"""Классификатор ЦИАН, часть Б блока «Диск и быстрые победы» (23.12.2026).

Решение мастера по сухому прогону 17.12: realtor_not_commerce — тип частных
собственников в API ЦИАН (считать собственником), коллтрекинг площадки — не
агентский сигнал, память этих двух старых правил стирается. На сервере из-за
них агентом был каждый лот ЦИАН с настоящим оффером (7759 из 7759), а в выдаче
оставались только лоты без оффера с пустыми карточками.

Что проверяет файл (всё офлайн, на временной базе):
  * тип realtor_not_commerce не агентский; агентские типы и будущие realtor_*
    остаются агентскими;
  * лот с этим типом решается по флагам площадки: isAgent=true или
    isByHomeowner=false — агент, иначе собственник;
  * коллтрекинг площадки не даёт ни hard, ни soft-веса, пока правило выключено;
  * память user_type_agent снимается, когда оффер называет собственнический
    тип; память выключенного правила не вспоминается; без оффера память стоит;
  * прогон классификатора по базе переводит такие лоты 2 -> 1, сухой прогон
    ничего не пишет, повторный прогон ничего не меняет;
  * мягкие сигналы (общий телефон, «у собственника уже есть агент») и метка
    человека по-прежнему сильнее типа собственника.

Запуск: python -m unittest test_cian_owner_type -v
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
import owner_classifier

# Оффер частного собственника ЦИАН: некоммерческий пакет, коллтрекинг включён
# (так выглядит 3623 из 4198 таких лотов в буфере ноутбука на 23.12.2026).
PRIVATE_OWNER = {
    "isByHomeowner": True,
    "isCalltrackingEnabled": True,
    "phones": [{"countryCode": "7", "number": "9161234567"}],
    "user": {"isAgent": False, "userType": "realtor_not_commerce",
             "cianUserId": 4242},
}
# Память старого правила (до 23.12.2026) в verdict_rules такого лота.
OLD_MEMORY = ("user_type_agent; calltracking_platform; "
              "hard_agent_override")
OWNER_RULES = "is_by_homeowner_true; is_owner_true; author_type_owner"
OLD_RULES = dict(hard_agent=dict(
    owner_classifier.load_rules()["hard_agent"], calltracking_enabled=True))


def private_owner(**changes):
    offer = {key: value for key, value in PRIVATE_OWNER.items()
             if key != "user"}
    offer["user"] = dict(PRIVATE_OWNER["user"])
    for key, value in changes.items():
        if key == "user":
            offer["user"].update(value)
        else:
            offer[key] = value
    return offer


class RulesFileCase(unittest.TestCase):
    """Правила — в owner_rules.json, не в коде: файл говорит то же самое."""

    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()

    def test_private_owner_type_is_listed_as_owner(self):
        hard = self.rules["hard_agent"]
        self.assertNotIn("realtor_not_commerce", hard["user_types"])
        self.assertNotIn("REALTOR_NOT_COMMERCE", hard["author_types"])
        self.assertEqual(hard["user_types_owner"], ["realtor_not_commerce"])
        self.assertFalse(hard["calltracking_enabled"])
        self.assertEqual(self.rules["version"], 3)

    def test_user_type_decision_table(self):
        agent = owner_classifier._user_type_is_agent
        self.assertFalse(agent("realtor_not_commerce", self.rules))
        self.assertFalse(agent(" Realtor_Not_Commerce ", self.rules))
        for user_type in ("realtor", "realtor_based", "realtor_future",
                          "agent", "agency", "developer", "builder",
                          "AGENT"):
            self.assertTrue(agent(user_type, self.rules), user_type)
        for user_type in ("owner", "private", "", None):
            self.assertFalse(agent(user_type, self.rules), user_type)

    def test_switched_off_rule_is_not_a_hard_rule_name(self):
        # выключенное правило не помнит память — иначе его не отключить
        names = owner_classifier.hard_rule_names(self.rules)
        self.assertNotIn("calltracking_platform", names)
        for name in ("user_is_agent", "user_type_agent", "author_type_agent",
                     "is_by_homeowner_false", "human_marked_agent",
                     "text_self_identified_agent"):
            self.assertIn(name, names)
        switched_on = dict(self.rules, hard_agent=OLD_RULES["hard_agent"])
        self.assertIn("calltracking_platform",
                      owner_classifier.hard_rule_names(switched_on))


class ClassifyCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()

    def verdict(self, row, raw, rules=None):
        return owner_classifier.classify(
            row, {"raw": raw}, rules or self.rules, {}, {})

    def test_private_owner_is_owner_despite_calltracking(self):
        row = {"author_type": "собственник", "is_owner": 1,
               "is_by_homeowner": 1, "is_calltracking_enabled": 1,
               "phone_is_calltracking": 1, "phone": "+79161234567"}
        self.assertEqual(self.verdict(row, private_owner()),
                         (1, OWNER_RULES, 0))

    def test_platform_flags_decide(self):
        # строка базы ещё без флага собственника (is_by_homeowner) — решает оффер
        row = {"author_type": "собственник", "is_owner": 1,
               "is_calltracking_enabled": 1, "phone_is_calltracking": 1}
        verdict, rules, _ = self.verdict(row, private_owner(
            user={"isAgent": True}))
        self.assertEqual((verdict, rules), (2, "user_is_agent; "
                                             "hard_agent_override"))
        verdict, rules, _ = self.verdict(row, private_owner(
            isByHomeowner=False, user={"isAgent": False}))
        self.assertEqual((verdict, rules),
                         (2, "is_by_homeowner_false; hard_agent_override"))
        # ни флага собственника, ни флага агента в оффере: остаются старый
        # бейдж и author_type — вердикт тот же, что у записи «только id»
        verdict, rules, score = self.verdict(row, private_owner(
            isByHomeowner=None, isCalltrackingEnabled=None))
        self.assertEqual((verdict, rules, score),
                         (1, "is_owner_true; author_type_owner", 1))

    def test_agent_types_untouched(self):
        row = {"author_type": "собственник", "is_owner": 1,
               "is_by_homeowner": 1, "is_calltracking_enabled": 1,
               "phone_is_calltracking": 1}
        for user_type in ("realtor", "realtor_based", "realtor_future"):
            verdict, rules, _ = self.verdict(row, private_owner(
                user={"userType": user_type, "isAgent": False}))
            self.assertEqual((verdict, rules),
                             (2, "user_type_agent; hard_agent_override"),
                             user_type)

    def test_author_type_of_adapter_is_not_agent(self):
        # адаптер sources/cian.py пишет тип автора в author_type — тот же тип
        # там тоже не агентский
        row = {"author_type": "realtor_not_commerce", "is_owner": 1,
               "is_by_homeowner": 1, "is_calltracking_enabled": 1,
               "phone_is_calltracking": 1}
        self.assertEqual(self.verdict(row, {}),
                         (1, "is_by_homeowner_true; is_owner_true", 0))

    def test_calltracking_gives_nothing_while_switched_off(self):
        row = {"author_type": "OWNER", "is_owner": 1, "is_by_homeowner": 1,
               "is_calltracking_enabled": 1, "phone_is_calltracking": 1}
        verdict, rules, score = self.verdict(row, {
            "isByHomeowner": True, "isCalltrackingEnabled": True})
        self.assertEqual((verdict, score), (1, 0))
        self.assertNotIn("calltracking", rules)
        # включено обратно — как раньше: приём звонков через площадку это hard
        verdict, rules, _ = self.verdict(row, {
            "isByHomeowner": True, "isCalltrackingEnabled": True},
            dict(self.rules, hard_agent=OLD_RULES["hard_agent"]))
        self.assertEqual(verdict, 2)
        self.assertIn("calltracking_platform", rules)

    def test_soft_signals_still_override_the_owner_type(self):
        row = {"author_type": "собственник", "is_owner": 1,
               "is_by_homeowner": 1, "is_calltracking_enabled": 1,
               "phone_is_calltracking": 1, "phone": "+79161234567"}
        # «у собственника уже есть агент» — вес 2: для риэлтора лид мёртв
        verdict, rules, _ = self.verdict(row, private_owner(description=(
            "Продаю квартиру. Есть свой риэлтор, в услугах не нуждаюсь.")))
        self.assertEqual((verdict, rules),
                         (2, "text_owner_has_agent; soft_agent_override"))
        # самоназванный агент — hard
        verdict, rules, _ = self.verdict(row, private_owner(description=(
            "Меня зовут Аркадий, я агент по недвижимости.")))
        self.assertEqual((verdict, rules),
                         (2, "text_self_identified_agent; "
                             "hard_agent_override"))
        # один общий телефон (3 лота) — мягкий вес 1, вердикт на грани
        counts = {"9161234567": 3}
        verdict, rules, score = owner_classifier.classify(
            row, {"raw": private_owner()}, self.rules, counts, {})
        self.assertEqual((verdict, score), (1, 1))
        self.assertNotIn("phone_shared", rules)

    def test_human_mark_still_final(self):
        row = {"author_type": "собственник", "is_owner": 1, "is_by_homeowner": 1,
               "verdict_rules": "human_marked_agent"}
        self.assertEqual(self.verdict(row, private_owner()),
                         (2, "human_marked_agent", 0))


class MemoryCase(unittest.TestCase):
    """Память старых правил стирается самим прогоном классификатора."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cian_owner_type_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row
        db_schema.ensure(self.conn)
        self.rules = owner_classifier.load_rules()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lot(self, lid, offer=None, **columns):
        """Строка лота в базе (как её оставил старый конвейер) и его запись
        в буфере; offer=None — лота в буфере нет."""
        url = "https://www.cian.ru/sale/flat/%s/" % lid
        values = {"url": url, "city": "Одинцово", "source": "cian",
                  "price": 5_000_000,
                  "author_type": "собственник", "is_owner": 1,
                  "is_by_homeowner": 1, "is_calltracking_enabled": 1,
                  "phone": "+7916" + lid.zfill(7), "phone_is_calltracking": 1,
                  "verdict": 2, "verdict_rules": OLD_MEMORY}
        values.update(columns)
        self.conn.execute(
            "INSERT INTO listings (url, city, source, price, author_type, "
            "is_owner, is_by_homeowner, is_calltracking_enabled, phone, "
            "phone_is_calltracking, verdict, verdict_rules) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(values[name] for name in (
                "url", "city", "source", "price", "author_type", "is_owner",
                "is_by_homeowner", "is_calltracking_enabled", "phone",
                "phone_is_calltracking", "verdict", "verdict_rules")))
        self.conn.commit()
        if offer is None:
            return None
        return {lid: {"city": "Одинцово", "source": "cian", "raw": offer}}

    def row(self, lid):
        return tuple(self.conn.execute(
            "SELECT verdict, verdict_rules FROM listings WHERE url=?",
            ("https://www.cian.ru/sale/flat/%s/" % lid,)).fetchone())

    def test_dry_run_reports_and_writes_nothing(self):
        listings = self.lot("101", private_owner())
        stats = owner_classifier.run(self.conn, listings, apply=False)
        self.assertEqual(stats["changes"], {"2->1": 1})
        self.assertEqual((stats["verdicts"][1], stats["updated"]), (1, 0))
        self.assertEqual(self.row("101"), (2, OLD_MEMORY))

    def test_run_releases_memory_and_is_idempotent(self):
        listings = self.lot("101", private_owner())
        stats = owner_classifier.run(self.conn, listings, apply=True)
        self.assertEqual(stats["changes"], {"2->1": 1})
        self.assertEqual(self.row("101"), (1, OWNER_RULES))
        again = owner_classifier.run(self.conn, listings, apply=True)
        self.assertEqual(again["updated"], 0)
        self.assertEqual(self.row("101"), (1, OWNER_RULES))

    def test_real_agent_memory_survives_full_runs(self):
        # соседний лот: настоящий агент (realtor_based) — память и вердикт на месте
        listings = self.lot("101", private_owner(
            user={"userType": "realtor_based", "isAgent": False}))
        stats = owner_classifier.run(self.conn, listings, apply=True)
        self.assertEqual(stats["changes"], {})
        self.assertEqual(self.row("101"),
                         (2, "user_type_agent; hard_agent_override"))

    def test_memory_stays_when_offer_is_gone(self):
        # лот выпал из буфере («только id»): стирать память не по чему
        self.lot("101")
        stats = owner_classifier.run(self.conn, {}, apply=True)
        self.assertEqual(stats["changes"], {})
        self.assertEqual(self.row("101"),
                         (2, "user_type_agent; hard_agent_override"))

    def test_search_and_counts_after_run(self):
        import webapp
        listings = {}
        listings.update(self.lot("101", private_owner()))
        listings.update(self.lot("102", private_owner(user={"isAgent": True})))
        self.assertEqual(webapp.search(self.db, limit=10)["total"], 0)
        owner_classifier.run(self.conn, listings, apply=True)
        self.assertEqual(self.row("101"), (1, OWNER_RULES))
        self.assertEqual(self.row("102")[0], 2)
        self.assertEqual(webapp.search(self.db, limit=10)["total"], 1)


if __name__ == "__main__":
    unittest.main()
