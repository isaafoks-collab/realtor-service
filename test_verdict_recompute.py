# -*- coding: utf-8 -*-
"""Регресс: вердикт протухает, когда данные лота меняются между прогонами.

Инцидент 01.12.2026: 19 лотов ЦИАН лежали в выдаче с verdict=1, хотя в
listings.json у них уже был полный оффер с userType=realtor_not_commerce и
коллтрекингом. Вердикт посчитали один раз по записи «только id» (бейдж
«Собственник» из HTML), а json_to_db досчитывал только verdict IS NULL.

Правила, которые проверяет файл:
  * конвейер пересчитывает все вердикты, а не только пустые;
  * сильный признак не забывается, когда данные источника пропали;
  * метка человека переживает прогон конвейера;
  * по тексту объявления видны самоназванный агент и «агент уже есть»;
  * полный прогон и пересчёт при слиянии дают один вердикт;
  * с 23.12.2026 (решение мастера): realtor_not_commerce — тип частных
    собственников ЦИАН, коллтрекинг — не агентский сигнал; память этих двух
    старых правил снимается, как только оффер на месте (PrivateOwnerTypeCase).

Запуск: python -m unittest test_verdict_recompute -v
"""
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_schema
import mark_call
import owner_classifier
import webapp
from sources import dedup
from test_f2_sources import make_raw, telegram_raw

URL = "https://www.cian.ru/sale/flat/900001/"
OWNER_RULES = "is_owner_true; author_type_owner"
AGENT_RULES = "user_type_agent; hard_agent_override"
# Вердикт частного собственника ЦИАН с полным оффером (isByHomeowner=true,
# тип realtor_not_commerce, коллтрекинг включён).
PRIVATE_OWNER_RULES = "is_by_homeowner_true; is_owner_true; author_type_owner"
# Что писало старое правило (до 23.12.2026) в verdict_rules таким лотам.
OLD_RULES_MEMORY = "user_type_agent; calltracking_platform; hard_agent_override"

# Запись «только id»: ЦИАН в HTML-режиме отдаёт id без оффера, собственник
# опознан по бейджу на карточке.
ID_ONLY = {"city": "Домодедово", "raw": {"id": "900001", "raw": {}}}
# Тот же лот, когда ЦИАН отдал полный оффер: агент (realtor_based) под флагом
# собственника и с коллтрекингом.
FULL_OFFER = {
    "id": 900001,
    "bargainTerms": {"price": 5610000},
    "roomsCount": 2,
    "totalArea": 38.0,
    "description": "Продается 2-комн квартира, документы готовы.",
    "geo": {"userInput": "Домодедово, улица Ленина, 1"},
    "phones": [{"countryCode": "7", "number": "9878010367"}],
    "isCalltrackingEnabled": True,
    "isByHomeowner": True,
    "user": {"isAgent": False, "userType": "realtor_based",
             "cianUserId": 111},
}
FULL = {"city": "Домодедово", "raw": FULL_OFFER}


class ConverterMixin:
    """json_to_db.py во временной папке: прогон на одном лоте, чтение строки."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="verdict_recompute_")
        cls.db = os.path.join(cls.tmp, "listings.db")
        cls.json_path = os.path.join(cls.tmp, "data", "listings.json")
        os.makedirs(os.path.dirname(cls.json_path))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def convert(cls, listing, owners):
        with pathlib.Path(cls.json_path).open("w", encoding="utf-8") as handle:
            json.dump({"listings": {"900001": listing}, "owners": owners},
                      handle, ensure_ascii=False)
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "json_to_db.py")],
            cwd=cls.tmp, env=env, capture_output=True, text=True,
            encoding="utf-8")
        if proc.returncode != 0:
            raise AssertionError("json_to_db: код %s\n%s%s" % (
                proc.returncode, proc.stdout[-500:], proc.stderr[-1500:]))

    @classmethod
    def lot(cls):
        conn = sqlite3.connect(cls.db)
        try:
            return conn.execute(
                "SELECT verdict, verdict_rules, price FROM listings "
                "WHERE url=?", (URL,)).fetchone()
        finally:
            conn.close()


class ConverterRunCase(ConverterMixin, unittest.TestCase):
    """Три прогона на одном лоте: память сильного признака и метка человека."""

    def test_1_id_only_owner_gets_one(self):
        ConverterRunCase.convert(ID_ONLY, ["900001"])
        self.assertEqual(self.lot(), (1, OWNER_RULES, None))

    def test_2_full_offer_recomputes_to_agent(self):
        """Инцидент: раньше вердикт оставался 1 — пересчитывали только NULL."""
        ConverterRunCase.convert(FULL, ["900001"])
        self.assertEqual(self.lot(), (2, AGENT_RULES, 5610000.0))
        result = webapp.search(self.db, city="Домодедово", limit=10)
        self.assertEqual(result["total"], 0, "агент остался в выдаче")

    def test_3_dried_up_data_does_not_forget_agent(self):
        """Данные снова «только id»: сильный признак не забывается."""
        ConverterRunCase.convert(ID_ONLY, ["900001"])
        self.assertEqual(self.lot(), (2, AGENT_RULES, None))

    def test_4_second_full_run_is_noop(self):
        ConverterRunCase.convert(FULL, ["900001"])
        self.assertEqual(self.lot(), (2, AGENT_RULES, 5610000.0))

    def test_5_human_mark_survives_converter(self):
        conn = sqlite3.connect(self.db)
        try:
            db_schema.ensure(conn)
            mark_call.mark_call(conn, URL, "agent", apply=True)
        finally:
            conn.close()
        ConverterRunCase.convert(FULL, ["900001"])
        self.assertEqual(self.lot(), (2, "human_marked_agent", 5610000.0))


PRIVATE_OWNER_OFFER = dict(FULL_OFFER, user={
    "isAgent": False, "userType": "realtor_not_commerce", "cianUserId": 222})
PRIVATE_OWNER = {"city": "Домодедово", "raw": PRIVATE_OWNER_OFFER}


class PrivateOwnerTypeCase(ConverterMixin, unittest.TestCase):
    """realtor_not_commerce — частный собственник ЦИАН (23.12.2026, решение
    мастера по сухому прогону 17.12): коллтрекинг площадки и этот тип не
    делают лот агентским, память старых правил снимается самим конвейером."""

    @classmethod
    def remember_old_rules(cls):
        """База в состоянии до 23.12.2026: лот с этим оффером был агентом."""
        cls.convert(PRIVATE_OWNER, ["900001"])
        conn = sqlite3.connect(cls.db)
        try:
            conn.execute("UPDATE listings SET verdict=2, verdict_rules=? "
                         "WHERE url=?", (OLD_RULES_MEMORY, URL))
            conn.commit()
        finally:
            conn.close()

    def test_1_private_owner_with_calltracking_is_owner(self):
        PrivateOwnerTypeCase.convert(PRIVATE_OWNER, ["900001"])
        self.assertEqual(self.lot(), (1, PRIVATE_OWNER_RULES, 5610000.0))
        result = webapp.search(self.db, city="Домодедово", limit=10)
        self.assertEqual(result["total"], 1, "собственник не попал в выдачу")

    def test_2_pipeline_releases_memory_of_old_rules(self):
        # сервер и ноутбук хранят память старого правила: лот остался бы
        # агентом навсегда, даже с новыми правилами, — конвейер снимает её
        # в первом же прогоне, пока оффер на месте
        PrivateOwnerTypeCase.remember_old_rules()
        self.assertEqual(self.lot(), (2, OLD_RULES_MEMORY, 5610000.0))
        PrivateOwnerTypeCase.convert(PRIVATE_OWNER, ["900001"])
        self.assertEqual(self.lot(), (1, PRIVATE_OWNER_RULES, 5610000.0))

    def test_3_data_gone_owner_stays_by_platform_flag(self):
        # после снятия памяти оффер ушёл («только id»): вердикт держится на
        # флаге площадки из записи (обогащение не затирается); у настоящего
        # агента память без оффера не забывается — ConverterRunCase, шаг 3
        PrivateOwnerTypeCase.remember_old_rules()
        PrivateOwnerTypeCase.convert(PRIVATE_OWNER, ["900001"])
        PrivateOwnerTypeCase.convert(ID_ONLY, ["900001"])
        self.assertEqual(self.lot(), (1, PRIVATE_OWNER_RULES, None))

    def test_4_platform_flags_still_make_agent(self):
        # тот же тип, но ЦИАН говорит «агент» или «не собственник»
        flagged = dict(PRIVATE_OWNER_OFFER, user=dict(
            PRIVATE_OWNER_OFFER["user"], isAgent=True))
        self.convert({"city": "Домодедово", "raw": flagged}, ["900001"])
        self.assertEqual(self.lot(), (2, "user_is_agent; hard_agent_override",
                                      5610000.0))
        not_homeowner = dict(PRIVATE_OWNER_OFFER, isByHomeowner=False)
        self.convert({"city": "Домодедово", "raw": not_homeowner}, ["900001"])
        # память user_is_agent от прошлого прогона осталась — она и должна
        # остаться: правило типа снялось бы, а флаг «это агент» не забывается
        self.assertEqual(self.lot(),
                         (2, "user_is_agent; is_by_homeowner_false; "
                             "hard_agent_override", 5610000.0))

    def test_5_human_mark_wins_over_owner_type(self):
        self.convert(PRIVATE_OWNER, ["900001"])
        conn = sqlite3.connect(self.db)
        try:
            db_schema.ensure(conn)
            mark_call.mark_call(conn, URL, "agent", apply=True)
        finally:
            conn.close()
        self.convert(PRIVATE_OWNER, ["900001"])
        self.assertEqual(self.lot()[1], "human_marked_agent")


class OneVerdictFunctionCase(unittest.TestCase):
    """Полный прогон и пересчёт при слиянии — одна функция verdict_for."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="verdict_one_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        db_schema.ensure(self.conn)
        self.rules = owner_classifier.load_rules()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lot(self):
        return tuple(self.conn.execute(
            "SELECT verdict, verdict_rules FROM listings").fetchone())

    def test_platform_agent_is_not_hidden_by_social_owner(self):
        """Яндекс: OWNER, соцпост: собственник, ЦИАН: риэлтор.
        Любой путь даёт verdict=2 — агентский признак источника не теряется."""
        dedup.run(self.conn, [
            make_raw("yandex", "222", cadastral_number=None, price=None,
                     is_calltracking_enabled=None, phone_is_calltracking=None,
                     raw_json={"userType": "OWNER", "description": "Квартира"}),
            telegram_raw("channel:1", cadastral_number=None, price=None,
                         is_owner_hint=0, is_by_homeowner=None,
                         author_type=None, phone=None),
        ])
        owner = self.lot()
        self.assertEqual(owner[0], 1)
        self.assertIn("social_owner_markers", owner[1])
        agent = make_raw(
            "cian", "111", cadastral_number=None, price=None,
            phone="+79160000001", is_calltracking_enabled=1,
            phone_is_calltracking=1, author_type="REALTOR_BASED",
            is_by_homeowner=1, raw_json={
                "userType": "realtor_based",
                "user": {"userType": "realtor_based",
                         "isAgent": False},
                "description": "Квартира"})
        dedup.run(self.conn, [agent])
        merged = self.lot()
        self.assertEqual(merged[0], 2)
        self.assertIn("user_type_agent", merged[1])

        stats = owner_classifier.run(self.conn, {}, apply=True)
        self.assertEqual(stats["updated"], 0,
                         "полный прогон разошёлся с пересчётом при слиянии")
        self.assertEqual(self.lot(), merged)

    def test_json_offer_counts_as_evidence(self):
        """Оффер из listings.json — такое же доказательство, как raw_listings:
        тип агента виден полному прогону и при слиянии."""
        url = "https://realty.yandex.ru/offer/555/"
        self.conn.execute(
            "INSERT INTO listings (url, city, source, author_type, is_owner, "
            "verdict, verdict_rules) VALUES (?,?,?,?,?,?,?)",
            (url, "Одинцово", "yandex", "OWNER", 1, 1, "author_type_owner"))
        self.conn.execute(
            "INSERT INTO raw_listings (source, source_id, fetched_at) "
            "VALUES ('telegram','c:1','2026-12-01T00:00:00')")
        self.conn.execute(
            "INSERT INTO listing_sources (listing_id, source, source_id, "
            "first_seen, last_seen) VALUES (?,?,?,?,?)",
            (url, "telegram", "c:1", "2026-12-01T00:00:00",
             "2026-12-01T00:00:00"))
        self.conn.commit()
        listings = {"y_555": {"source": "yandex", "url": url,
                             "city": "Одинцово",
                             "raw": {"userType": "AGENCY"}}}
        stats = owner_classifier.run(self.conn, listings, apply=True)
        self.assertEqual(stats["changes"], {"1->2": 1})
        self.assertEqual(self.lot()[0], 2)
        self.assertIn("author_type_agent", self.lot()[1])


class TextAgentRulesCase(unittest.TestCase):
    """Текст объявления: самоназванный агент (hard) и «агент уже есть»."""

    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()

    def verdict(self, description, **row_extra):
        # Собственник по всем полям площадки — решает только текст.
        row = {"author_type": "OWNER", "is_owner": 1, "is_by_homeowner": 1,
               "is_calltracking_enabled": 0, "phone_is_calltracking": 0,
               "description_short": description[:300]}
        row.update(row_extra)
        return owner_classifier.classify(
            row, {"raw": {"description": description, "isByHomeowner": True}},
            self.rules, {}, {})

    def test_self_identified_agent_is_hard(self):
        for text in ("Я, Елена, агент, самый чистый район Москвы.",
                     "Агент !!!Продается уютная трехкомнатная квартира.",
                     "Меня зовут Аркадий, я агент по недвижимости с опытом.",
                     "Продаю квартиру. Ваш риэлтор.",
                     "Я собственник и риелтор в одном лице.",
                     "Агентство. Продажа квартиры.",
                     "Продаю квартиру, работаю риэлтором десять лет."):
            with self.subTest(text=text):
                verdict, rules, _ = self.verdict(text)
                self.assertEqual(verdict, 2)
                self.assertIn("text_self_identified_agent", rules)
                self.assertIn("hard_agent_override", rules)

    def test_owner_refusals_are_not_agents(self):
        for text in ("Я собственник, риэлтор мне не нужен, не беспокоить.",
                     "Продаю сам, без агентов и комиссии.",
                     "Услуги риэлтора не нужны.",
                     "Продаёт непосредственно собственник, а не агентство "
                     "недвижимости или риелтор.",
                     "Покупателю не потребуется оплачивать услуги риэлтора.",
                     "Я не агент, продаю свою квартиру.",
                     "Продаю квартиру. Агентам просьба не беспокоиться.",
                     "Риэлторов прошу не звонить, есть вопросы по телефону."):
            with self.subTest(text=text):
                verdict, rules, _ = self.verdict(text)
                self.assertEqual(verdict, 1, rules)
                self.assertNotIn("text_self_identified_agent", rules)
                self.assertNotIn("text_owner_has_agent", rules)

    def test_owner_with_agent_is_not_a_clean_owner(self):
        for text in ("Продаю квартиру. Есть свой риэлтор, в услугах не нуждаюсь.",
                     "Агент есть, просьба не предлагать свои услуги.",
                     "У собственника есть свой агент.",
                     "Работаю с агентом! Предлагаю вашему вниманию квартиру.",
                     "Сделка будет в сопровождении с риелтором.",
                     "Продажей будет заниматься наш агент.",
                     "Сделку сопровождает мой риэлтор.",
                     "Мы уже сотрудничаем с риэлтором.",
                     "Имеется свой риэлтор. Риэлторам без клиентов не звонить."):
            with self.subTest(text=text):
                verdict, rules, _ = self.verdict(text)
                self.assertEqual(verdict, 2)
                self.assertIn("text_owner_has_agent", rules)
                self.assertIn("soft_agent_override", rules)

    def test_buyer_side_agent_is_not_a_leak(self):
        """Агент покупателя — не агент продавца: собственник остаётся чистым."""
        for text in ("Если вы работаете с риэлтором, его вознаграждение "
                     "оплачивается сверх моей цены.",
                     "Агентство недвижимости покупателя — приветствуется.",
                     "Если у вас есть агент, готов к сотрудничеству.",
                     "Юридическое сопровождение сделки за мой счёт.",
                     "Без сопровождения риэлтора, всё оформим в МФЦ сами.",
                     "Агентам звонить при наличии покупателя.",
                     "Приглашайте своего агента на показ."):
            with self.subTest(text=text):
                verdict, rules, _ = self.verdict(text)
                self.assertEqual(verdict, 1, rules)

    def test_homoglyphs_do_not_hide_markers(self):
        """Латинские двойники букв («пpодaжа oт cобственника») нормализуются."""
        verdict, rules, _ = self.verdict(
            "Прoдaжа oт cобственника. Еcть cвoй pиeлтоp.")
        self.assertEqual(verdict, 2)
        self.assertIn("text_owner_has_agent", rules)
        verdict, rules, _ = self.verdict(
            "Прoдaжа oт cобственника, бeз кoмиccии и пocpeдникoв.")
        self.assertEqual(verdict, 1, rules)

    def test_text_rules_do_not_touch_social_posts(self):
        """Соцпост живёт по social-маркерам (мягкие), как решили в F2."""
        row = {"author_type": None, "is_by_homeowner": None,
               "is_calltracking_enabled": None, "phone_is_calltracking": None,
               "phone": None, "agent_risk": 0, "description_short": ""}
        rec = {"raw": {"text": "Собственник, продаю. Есть свой риэлтор.",
                       "_social": True, "_social_source": "telegram"}}
        verdict, rules, _ = owner_classifier.classify(
            row, rec, self.rules, {}, {})
        self.assertEqual(verdict, 2)
        self.assertIn("social_agent_markers", rules)
        self.assertNotIn("text_owner_has_agent", rules)


class HardMemoryCase(unittest.TestCase):
    """Сильный признак остаётся в verdict_rules, когда данные пропали."""

    @classmethod
    def setUpClass(cls):
        cls.rules = owner_classifier.load_rules()

    def test_hard_rules_are_remembered(self):
        remembered = {"author_type": "собственник", "is_owner": 1,
                      "verdict_rules": "user_type_agent; calltracking_platform; "
                                       "hard_agent_override"}
        # память работающего правила (user_type_agent) держит лот агентом;
        # память выключенного (calltracking_platform, 23.12.2026) не вспоминается
        verdict, rules, _ = owner_classifier.classify(
            remembered, {"raw": {}}, self.rules, {}, {})
        self.assertEqual((verdict, rules),
                         (2, "user_type_agent; hard_agent_override"))
        # Новый признак добавляется, прежние не пропадают.
        remembered["verdict_rules"] = "user_type_agent"
        verdict, rules, _ = owner_classifier.classify(
            dict(remembered, author_type="AGENT"), {"raw": {}},
            self.rules, {}, {})
        self.assertEqual(rules, "user_type_agent; author_type_agent; "
                                "hard_agent_override")

    def test_switched_off_rule_is_not_remembered(self):
        # правило коллтрекинга выключено: его память больше не делает лот
        # агентом — решают остальные доказательства (здесь — собственник)
        row = {"author_type": "собственник", "is_owner": 1,
               "verdict_rules": "calltracking_platform; hard_agent_override"}
        verdict, rules, _ = owner_classifier.classify(
            row, {"raw": {}}, self.rules, {}, {})
        self.assertEqual((verdict, rules), (1, "is_owner_true; author_type_owner"))
        # выключатель в правилах: включено — память снова считается
        switched_on = dict(self.rules, hard_agent=dict(
            self.rules["hard_agent"], calltracking_enabled=True))
        verdict, rules, _ = owner_classifier.classify(
            row, {"raw": {}}, switched_on, {}, {})
        self.assertEqual((verdict, rules),
                         (2, "calltracking_platform; hard_agent_override"))

    def test_type_memory_goes_when_offer_names_an_owner_type(self):
        # 23.12.2026: оффер на месте и называет собственнический тип — память
        # user_type_agent снята; тип агентский или оффера нет — память стоит
        old = {"author_type": "собственник", "is_owner": 1,
               "verdict_rules": "user_type_agent; calltracking_platform; "
                                "hard_agent_override"}
        owner = {"raw": {"isByHomeowner": True, "isCalltrackingEnabled": True,
                         "user": {"isAgent": False,
                                  "userType": "realtor_not_commerce"}}}
        verdict, rules, _ = owner_classifier.classify(old, owner, self.rules,
                                                      {}, {})
        self.assertEqual((verdict, rules), (1, "is_by_homeowner_true; "
                                              "is_owner_true; author_type_owner"))
        for user_type in ("realtor_based", "realtor", "owner", "", None):
            offer = dict(owner["raw"], user={"isAgent": False,
                                             "userType": user_type})
            verdict, _, _ = owner_classifier.classify(
                old, {"raw": offer}, self.rules, {}, {})
            self.assertEqual(verdict, 2, user_type)
        verdict, rules, _ = owner_classifier.classify(
            old, {"raw": {}}, self.rules, {}, {})
        self.assertEqual((verdict, rules),
                         (2, "user_type_agent; hard_agent_override"))

    def test_soft_rules_are_not_remembered(self):
        """Текст может измениться («агент» ушёл) — soft-признак не прилипает."""
        gone = {"author_type": "OWNER", "is_owner": 1, "is_by_homeowner": 1,
                "verdict_rules": "text_owner_has_agent; soft_agent_override"}
        verdict, _, _ = owner_classifier.classify(
            gone, {"raw": {"description": "Продаю квартиру сама."}},
            self.rules, {}, {})
        self.assertEqual(verdict, 1)


if __name__ == "__main__":
    unittest.main()
