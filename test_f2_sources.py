# -*- coding: utf-8 -*-
"""F2: мультиисточники, дедуп-каскад, соцрегэкспы и пересчёт вердикта.

Запуск: python -m unittest test_f2_sources -v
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
from sources import cian, dedup, social, telegram, vk, yandex
from sources.base import RawListing, SourceBlocked

FIXTURE = os.path.join(HERE, "fixtures", "telegram_real_posts.json")


def make_raw(source, source_id, **overrides):
    data = {
        "source": source,
        "source_id": source_id,
        "city": "Одинцово",
        "address": "Одинцово, ул. Молодежная, д. 12",
        "price": 9_500_000,
        "rooms": "2",
        "area": 54.0,
        "phone": "+79161234567",
        "is_owner_hint": 1,
        "description": "2-комн, 54 кв.м., ул. Молодежная 12",
        "url": "https://example.test/%s/%s" % (source, source_id),
        "cadastral_number": "50:20:0010334:123",
        "author_type": "OWNER",
        "is_by_homeowner": 1,
        "is_calltracking_enabled": 0,
        "phone_is_calltracking": 0,
        "raw_json": {"description": "2-комн, 54 кв.м."},
    }
    data.update(overrides)
    return RawListing(**data)


def telegram_raw(source_id="channel:1", **overrides):
    text = ("Собственник, без комиссии. 2-комн, 54 кв.м., "
            "ул. Молодежная 12, 9 500 000 руб.")
    data = {
        "source": "telegram",
        "source_id": source_id,
        "city": "Одинцово",
        "address": "Одинцово, ул. Молодежная, д. 12",
        "price": 9_500_000,
        "rooms": "2",
        "area": 54.0,
        "phone": "+79161234567",
        "is_owner_hint": 1,
        "description": text,
        "url": "https://t.me/test/%s" % source_id.replace(":", "/"),
        "author_type": "OWNER",
        "is_by_homeowner": 1,
        "phone_is_calltracking": 0,
        "raw_json": {
            "text": text,
            "_social": True,
            "_social_source": "telegram",
        },
    }
    data.update(overrides)
    return RawListing(**data)


class F2DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="f2_sources_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.conn = sqlite3.connect(self.db)
        db_schema.ensure(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()[0]

    def test_three_sources_one_listing_three_sources(self):
        raws = [
            make_raw("cian", "111"),
            make_raw("yandex", "222", raw_json={"userType": "OWNER"}),
            telegram_raw(),
        ]
        stats = dedup.run(self.conn, raws)
        self.assertEqual(self.one("SELECT COUNT(*) FROM listings"), 1)
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM listing_sources"), 3)
        sources = {row[0] for row in self.conn.execute(
            "SELECT source FROM listing_sources")}
        self.assertEqual(sources, {"cian", "yandex", "telegram"})
        row = self.conn.execute(
            "SELECT verdict, phone, phone_source, cadastral_number "
            "FROM listings").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], "+79161234567")
        self.assertEqual(row[2], "social")
        self.assertEqual(row[3], "50:20:0010334:123")
        self.assertEqual(stats["new"]["cian"], 1)
        self.assertEqual(stats["dedup"]["yandex"], 1)
        self.assertEqual(stats["dedup"]["telegram"], 1)

        again = dedup.run(self.conn, raws)
        self.assertEqual(self.one("SELECT COUNT(*) FROM listings"), 1)
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM listing_sources"), 3)
        self.assertEqual(sum(again["new"].values()), 0)

    def test_merge_recalculates_verdict_to_agent(self):
        owner = make_raw("cian", "111")
        dedup.run(self.conn, [owner, telegram_raw()])
        self.assertEqual(self.one("SELECT verdict FROM listings"), 1)

        agent = make_raw(
            "yandex", "333", author_type="AGENT", is_by_homeowner=0,
            is_owner_hint=0, phone=None, raw_json={"userType": "AGENT"})
        dedup.run(self.conn, [agent])
        row = self.conn.execute(
            "SELECT verdict, verdict_rules FROM listings").fetchone()
        self.assertEqual(row[0], 2)
        self.assertIn("agent", row[1])

    def test_only_null_backfill_leaves_no_nulls(self):
        for number in range(3):
            self.conn.execute(
                "INSERT INTO listings (url, city, verdict) VALUES (?,?,NULL)",
                ("https://example/null/%d/" % number, "Одинцово"))
        self.conn.commit()
        stats = owner_classifier.run(
            self.conn, {}, apply=True, only_null=True)
        self.assertEqual(stats["total"], 3)
        verdicts = [row[0] for row in self.conn.execute(
            "SELECT verdict FROM listings")]
        self.assertEqual(len(verdicts), 3)
        self.assertTrue(all(verdict in (1, 2, -1) for verdict in verdicts))
        again = owner_classifier.run(
            self.conn, {}, apply=True, only_null=True)
        self.assertEqual(again["total"], 0)

    def test_address_cascade_and_structural_gate(self):
        first = make_raw("cian", "111", cadastral_number=None)
        second = make_raw(
            "yandex", "222", cadastral_number=None,
            address="Одинцово, Молодежная улица, 12",
            raw_json={"userType": "OWNER"})
        dedup.run(self.conn, [first, second])
        self.assertEqual(self.one("SELECT COUNT(*) FROM listings"), 1)
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM listing_sources"), 2)

        other_flat = telegram_raw(
            "channel:2", cadastral_number=None, rooms="3", area=80.0,
            price=12_000_000, address="Одинцово, ул. Молодежная, д. 12")
        dedup.run(self.conn, [other_flat])
        self.assertEqual(self.one("SELECT COUNT(*) FROM listings"), 2)

    def test_social_phone_beats_calltracking(self):
        cian_raw = make_raw(
            "cian", "111", phone="+79160000001",
            is_calltracking_enabled=1, phone_is_calltracking=1)
        tg = telegram_raw(phone="+79160000002")
        dedup.run(self.conn, [cian_raw, tg])
        row = self.conn.execute(
            "SELECT phone, phone_source, phone_is_calltracking, verdict "
            "FROM listings").fetchone()
        self.assertEqual(row[0], "+79160000002")
        self.assertEqual(row[1], "social")
        self.assertEqual(row[2], 0)
        # 23.12.2026: коллтрекинг площадки — не агентский сигнал (ЦИАН
        # включает его и собственникам); собственник остаётся собственником
        self.assertEqual(row[3], 1)

    def test_source_health_counters(self):
        dedup.record_health(self.conn, {
            "source": "cian", "status": "ok", "count": 10})
        dedup.record_health(self.conn, {
            "source": "cian", "status": "error", "error": "HTTP 429"})
        dedup.record_health(self.conn, {
            "source": "vk", "status": "blocked",
            "error": "blocked:needs_token"})
        self.conn.commit()
        row = self.conn.execute(
            "SELECT status, last_error, success_count, failure_count "
            "FROM source_health WHERE source='cian'").fetchone()
        self.assertEqual(row[0], "error")
        self.assertEqual(row[1], "HTTP 429")
        self.assertEqual(row[2], 1)
        self.assertEqual(row[3], 1)
        vk = self.conn.execute(
            "SELECT status, last_error FROM source_health "
            "WHERE source='vk'").fetchone()
        self.assertEqual(vk[0], "blocked")
        self.assertEqual(vk[1], "blocked:needs_token")


class F2SocialRegexCase(unittest.TestCase):
    def test_synthetic_owner_post(self):
        text = ("Продаю 2-комнатную квартиру, 54 кв.м., "
                "ул. Молодежная, д. 12, 8 916 123-45-67, "
                "9 500 000 руб. Собственник, без комиссии.")
        fields = social.extract_fields(text, city="Одинцово")
        self.assertEqual(fields["price"], 9_500_000)
        self.assertEqual(fields["phone"], "+79161234567")
        self.assertEqual(fields["rooms"], "2")
        self.assertEqual(fields["area"], 54.0)
        self.assertIn("Молодежная", fields["address"])
        self.assertIn("собственник", fields["owner_markers"])
        self.assertIn("без комиссии", fields["owner_markers"])
        self.assertEqual(fields["agent_markers"], [])

    def test_price_out_of_range_and_multiple(self):
        low = social.extract_fields("1-комн, 25 м², 900 000 руб.")
        self.assertIsNone(low["price"])
        self.assertTrue(any(item["reason"] == "price_out_of_range"
                            for item in low["diagnostics"]))
        many = social.extract_fields(
            "5 200 000 руб., залог 30 000 руб.")
        self.assertEqual(many["price"], 5_200_000)
        self.assertTrue(any(item["reason"] == "multiple_prices"
                            for item in many["diagnostics"]))

    def test_cadastral_and_negated_agent(self):
        fields = social.extract_fields(
            "Кадастровый номер 50:20:0010334:123. "
            "Без комиссии, агентов прошу не беспокоить.")
        self.assertEqual(fields["cadastral_number"], "50:20:0010334:123")
        self.assertEqual(fields["agent_markers"], [])

    def test_group_rules_post_is_not_candidate(self):
        raw, diagnostics = telegram.parse_post_text(
            "Правила группы\n"
            "Предлагаем ознакомиться с правилами публикации.",
            "odiapartsale", "1", city="Одинцово")
        self.assertIsNone(raw)
        self.assertTrue(any(item["reason"] == "stop_phrase"
                            for item in diagnostics))

    def test_stop_phrase_beats_price(self):
        raw, _ = telegram.parse_post_text(
            "Правила группы. Продаю 2-комн, 54 кв.м., "
            "ул. Молодежная 12, 9 500 000 руб.",
            "odiapartsale", "2", city="Одинцово")
        self.assertIsNone(raw)

    def test_post_without_price_is_not_candidate(self):
        raw, diagnostics = telegram.parse_post_text(
            "2-комн, 54 кв.м., ул. Молодежная 12, собственник.",
            "odiapartsale", "3", city="Одинцово")
        self.assertIsNone(raw)
        self.assertTrue(any(item["reason"] == "no_price"
                            for item in diagnostics))

    def test_real_posts(self):
        raws, diagnostics = telegram.load_fixture(FIXTURE, city="Одинцово")
        self.assertEqual(len(raws), 1)
        sale = raws[0]
        self.assertEqual(sale.price, 5_200_000)
        self.assertEqual(sale.rooms, "2")
        self.assertEqual(sale.area, 41.5)
        self.assertIn("Школьный", sale.address)
        reasons = {item["reason"] for item in diagnostics}
        self.assertIn("rent_skipped", reasons)
        self.assertIn("owner_marker_in_rent", reasons)
        self.assertIn("multiple_prices", reasons)
        owner = next(item for item in diagnostics
                     if item["reason"] == "owner_marker_in_rent")
        self.assertIn("собственник", owner["value"])


class F2AddressCase(unittest.TestCase):
    def test_same_address_different_format(self):
        first = dedup.normalize_address(
            "Одинцово, ул. Молодежная, д. 12", "Одинцово")
        second = dedup.normalize_address(
            "Одинцово, Молодежная улица, 12", "Одинцово")
        self.assertEqual(first, second)
        self.assertTrue(dedup.address_key_usable(first))
        other = dedup.normalize_address(
            "Одинцово, ул. Молодежная, д. 14", "Одинцово")
        self.assertNotEqual(first, other)
        self.assertFalse(dedup.address_key_usable("одинцово"))


class F2ClassifierSocialCase(unittest.TestCase):
    def test_social_owner_marker_gives_owner(self):
        rules = owner_classifier.load_rules()
        row = {
            "author_type": None, "is_by_homeowner": None,
            "is_calltracking_enabled": None, "phone_is_calltracking": None,
            "phone": None, "agent_risk": 0, "description_short": "",
        }
        rec = {"raw": {
            "text": "Продаю от собственника, без комиссии.",
            "_social": True, "_social_source": "telegram",
        }}
        verdict, rules_text, _ = owner_classifier.classify(
            row, rec, rules, {}, {})
        self.assertEqual(verdict, 1)
        self.assertIn("social_owner_markers", rules_text)

    def test_social_agent_marker_is_soft(self):
        rules = owner_classifier.load_rules()
        row = {
            "author_type": None, "is_by_homeowner": None,
            "is_calltracking_enabled": None, "phone_is_calltracking": None,
            "phone": None, "agent_risk": 0, "description_short": "",
        }
        rec = {"raw": {
            "text": "Агентство, комиссия 60%.",
            "_social": True, "_social_source": "telegram",
        }}
        verdict, rules_text, _ = owner_classifier.classify(
            row, rec, rules, {}, {})
        self.assertEqual(verdict, 2)
        self.assertIn("social_agent_markers", rules_text)


class F2AdaptersCase(unittest.TestCase):
    def test_cian_offer_to_raw(self):
        offer = {
            "id": 123,
            "bargainTerms": {"price": 10_500_000},
            "roomsCount": 2,
            "totalArea": 54.5,
            "description": "2-комн, ул. Молодежная 12",
            "geo": {"userInput": "Одинцово, ул. Молодежная, 12"},
            "phones": [{"countryCode": "7", "number": "9161234567"}],
            "cadastralNumber": "50:20:0010334:123",
            "userType": "OWNER",
            "isByHomeowner": True,
        }
        raw = cian.to_raw(offer, "Одинцово")
        self.assertEqual(raw.source, "cian")
        self.assertEqual(raw.source_id, "123")
        self.assertEqual(raw.price, 10_500_000)
        self.assertEqual(raw.phone, "+79161234567")
        self.assertEqual(raw.author_type, "OWNER")

    def test_yandex_record_to_raw(self):
        rec = {
            "id": "y_555",
            "city": "Одинцово",
            "price": 10_500_000,
            "rooms": "2",
            "area": 54.5,
            "address": "Одинцово, ул. Молодежная, 12",
            "is_owner": 1,
            "raw": {"offerId": "555", "userType": "OWNER"},
        }
        raw = yandex.to_raw(rec, "Одинцово")
        self.assertEqual(raw.source, "yandex")
        self.assertEqual(raw.source_id, "555")
        self.assertEqual(raw.price, 10_500_000)
        self.assertEqual(raw.author_type, "OWNER")

    def test_telegram_html_parser(self):
        html = (
            '<div class="tgme_widget_message" data-post="odiarenda/275">'
            '<div class="tgme_widget_message_text">'
            'Продаю 2-комн, 54 кв.м., ул. Молодежная 12, '
            '8 916 123-45-67, 9 500 000 руб. Собственник, без комиссии.'
            '</div>'
            '<time datetime="2026-11-30T12:00:00+03:00"></time>'
            '<a class="tgme_widget_message_photo_wrap" '
            'style="background-image:url(\'https://img.test/1.jpg\')"></a>'
            '</div>')
        raws, diagnostics = telegram.parse_channel_html(
            html, "odiarenda", city="Одинцово")
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0].price, 9_500_000)
        self.assertEqual(raws[0].rooms, "2")
        self.assertEqual(raws[0].area, 54.0)
        self.assertEqual(raws[0].phone, "+79161234567")
        self.assertTrue(raws[0].photos)
        self.assertEqual(raws[0].published_at, "2026-11-30T12:00:00+03:00")

    def test_vk_interface_and_blocked(self):
        item = {
            "id": 7,
            "text": ("2-комн, 54 кв.м., ул. Молодежная 12, "
                     "9 500 000 руб. Собственник."),
            "date": 1790000000,
            "attachments": [],
        }
        raw = vk.to_raw(item, "-123", "Одинцово")
        self.assertEqual(raw.source, "vk")
        self.assertEqual(raw.source_id, "-123:7")
        self.assertEqual(raw.price, 9_500_000)
        with self.assertRaises(SourceBlocked):
            vk.fetch("Одинцово", groups=[], token="test-token")

    def test_vk_rules_post_is_not_candidate(self):
        item = {
            "id": 8,
            "text": "Правила группы. Предлагаем ознакомиться.",
            "date": 1790000000,
            "attachments": [],
        }
        self.assertIsNone(vk.to_raw(item, "-123", "Одинцово"))


if __name__ == "__main__":
    unittest.main()
