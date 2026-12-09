# -*- coding: utf-8 -*-
"""Офлайн-тесты конвейера контактов: phone / address / photo_url.

Без сети: HTML ЦИАН и каталог Яндекса берутся из фикстур, json_to_db и
backfill_contacts гоняются во временной папке. Ничего не пишет в боевую базу.

Запуск: python -m unittest test_contacts_pipeline -v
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
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import backfill_contacts
import contacts
import db_schema
import parser_cian
import parser_yandex

# --- Фикстуры ---------------------------------------------------------------

CIAN_HTML = (
    '<html><body><script>'
    "window._cianConfig['frontend-serp'] = "
    "(window._cianConfig['frontend-serp'] || []).concat("
    + json.dumps([{"key": "initialState",
                   "value": {"results": {"offers": [
                       {"id": 111, "isCalltrackingEnabled": True,
                        "phones": [{"countryCode": "7", "number": "9878010367"}],
                        "photos": [{"isDefault": True,
                                    "fullUrl": "https://img.cian/1.jpg"}],
                        "geo": {"userInput": "Саратов, улица Ленина, 1"},
                        "isNeedHideExactAddress": False},
                       {"id": 222, "isCalltrackingEnabled": False,
                        "phones": [{"countryCode": "7", "number": "9172005830"}],
                        "photos": [{"fullUrl": "https://img.cian/2.jpg"}],
                        "geo": {"userInput": "Саратов, улица Мира, 2"},
                        "isNeedHideExactAddress": True},
                       {"id": 333, "isCalltrackingEnabled": True,
                        "photos": [{"fullUrl": "https://img.cian/3.jpg"}],
                        "geo": {"userInput": "Саратов, проспект Строителей, 3"},
                        "isNeedHideExactAddress": False},
                   ]}}}], ensure_ascii=False)
    + ");</script></body></html>"
)

YANDEX_OFFER = {
    "offerId": "7209998588639391466",
    "price": {"value": 5000000},
    "area": {"value": 42.5},
    "roomsTotal": 2,
    "floorsOffered": [3],
    "floorsTotal": 9,
    "location": {
        "address": "Саратов, улица Ленина, 1",
        "street": "улица Ленина",
        "geocoderAddress": "Россия, Саратов, улица Ленина, 1",
    },
    "mainImages": ["//avatars.mds.yandex.net/get-abc/1/photo.jpg"],
    "author": {"category": "OWNER", "encryptedPhoneNumbers": [{"x": "abc"}]},
    "description": "Тестовое описание",
    "creationDate": "2026-11-01T00:00:00",
}

OLD_TABLE_SQL = (
    "CREATE TABLE listings ("
    " url TEXT PRIMARY KEY, city TEXT, title TEXT, price INTEGER, rooms TEXT,"
    " area REAL, author_type TEXT, is_owner INTEGER, first_seen TEXT,"
    " last_seen TEXT, price_dropped INTEGER DEFAULT 0, agent_risk INTEGER,"
    " floor INTEGER, floors_total INTEGER, source TEXT, region TEXT,"
    " published_at TEXT, detected_at TEXT, sent_at TEXT)"
)


def make_cian_rec(lid, **offer):
    """Запись вида, как её кладёт parser_cian: {"city": ..., "raw": оффер}."""
    raw = {"id": int(lid)}
    raw.update(offer)
    return {"city": "Саратов", "raw": raw}


class TestContactsOf(unittest.TestCase):
    """contacts.contacts_of: только то, что есть в оффере."""

    def test_cian_phone_and_ct_flag(self):
        rec = make_cian_rec(111, isCalltrackingEnabled=True,
                            phones=[{"countryCode": "7", "number": "9878010367"}],
                            photos=[{"isDefault": True, "fullUrl": "https://img/1.jpg"}],
                            geo={"userInput": "Саратов, улица Ленина, 1"})
        phone, ct, address, photo = contacts.contacts_of(rec)
        self.assertEqual(phone, "+79878010367")
        self.assertEqual(ct, 1)
        self.assertEqual(address, "Саратов, улица Ленина, 1")
        self.assertEqual(photo, "https://img/1.jpg")

    def test_no_phone_means_no_ct_flag(self):
        rec = make_cian_rec(333, isCalltrackingEnabled=True,
                            geo={"userInput": "Саратов, проспект Строителей, 3"})
        phone, ct, address, photo = contacts.contacts_of(rec)
        self.assertIsNone(phone)
        self.assertIsNone(ct)      # флаг осмыслен только при наличии номера
        self.assertEqual(address, "Саратов, проспект Строителей, 3")
        self.assertIsNone(photo)

    def test_hidden_exact_address_uses_userinput(self):
        rec = make_cian_rec(222, isCalltrackingEnabled=False,
                            phones=[{"countryCode": "7", "number": "9172005830"}],
                            isNeedHideExactAddress=True,
                            geo={"userInput": "Саратов, улица Мира, 2",
                                 "buildingAddress": "Саратов, улица Мира, 2, кв. 5"})
        phone, ct, address, photo = contacts.contacts_of(rec)
        self.assertEqual(address, "Саратов, улица Мира, 2")
        self.assertEqual(ct, 0)

    def test_phone_from_user_phone_numbers(self):
        rec = make_cian_rec(444,
                            user={"phoneNumbers": ["+7 917 200-58-30"]})
        phone, *_ = contacts.contacts_of(rec)
        self.assertEqual(phone, "+79172005830")

    def test_garbage_phone_is_none(self):
        self.assertIsNone(contacts.norm_phone(None, "call me"))
        self.assertIsNone(contacts.norm_phone(None, ""))

    def test_yandex_contacts(self):
        rec = parser_yandex.extract(YANDEX_OFFER, "Саратов")
        phone, ct, address, photo = contacts.contacts_of(rec)
        self.assertIsNone(phone)                       # шифротекст не расшифровываем
        self.assertIsNone(ct)
        self.assertEqual(address, "Россия, Саратов, улица Ленина, 1")
        self.assertEqual(photo,
                         "https://avatars.mds.yandex.net/get-abc/1/photo.jpg")

    def test_yandex_without_photo(self):
        offer = dict(YANDEX_OFFER)
        offer.pop("mainImages")
        rec = parser_yandex.extract(offer, "Саратов")
        self.assertIsNone(rec["photo_url"])
        self.assertIsNone(contacts.contacts_of(rec)[3])

    def test_empty_raw_makes_nothing_up(self):
        phone, ct, address, photo = contacts.contacts_of({"raw": {}})
        self.assertEqual((phone, ct, address, photo), (None, None, None, None))


class TestOffersFromHtml(unittest.TestCase):
    """parser_cian.offers_from_html: полные офферы из страницы поиска."""

    def test_extracts_full_offers(self):
        offers = parser_cian.offers_from_html(CIAN_HTML)
        self.assertEqual(len(offers), 3)
        self.assertEqual([o["id"] for o in offers], [111, 222, 333])
        by_id = {o["id"]: o for o in offers}
        for o in offers:
            self.assertIn("geo", o)
            self.assertIn("photos", o)
        # Телефоны берутся там, где они есть; у 333 номера нет — не выдумываем.
        self.assertEqual(contacts.contacts_of({"raw": by_id[111]})[0],
                         "+79878010367")
        self.assertEqual(contacts.contacts_of({"raw": by_id[222]})[0],
                         "+79172005830")
        phone, _, address, photo = contacts.contacts_of({"raw": by_id[333]})
        self.assertIsNone(phone)      # номера нет — NULL, не выдумываем
        self.assertEqual(photo, "https://img.cian/3.jpg")
        self.assertEqual(address, "Саратов, проспект Строителей, 3")

    def test_returns_empty_without_marker(self):
        self.assertEqual(parser_cian.offers_from_html("<html>пусто</html>"), [])

    def test_never_raises_on_broken_json(self):
        broken = ("window._cianConfig['frontend-serp'] = "
                  "(window._cianConfig['frontend-serp'] || []).concat([не--json")
        self.assertEqual(parser_cian.offers_from_html(broken), [])

    def test_collect_city_html_keeps_full_raw(self):
        """ID-only запись не затирает уже собранный полный raw."""
        full = [{"id": 111,
                 "phones": [{"countryCode": "7", "number": "9878010367"}],
                 "geo": {"userInput": "Саратов, улица Ленина, 1"}},
                {"id": 222, "geo": {"userInput": "Саратов, улица Мира, 2"}}]
        listings, owners, seen = {}, {}, set()
        parser_cian.collect_city_html(
            None, "Одинцово", listings, owners, seen, log=lambda *_: None,
            fetch=lambda *a: (full, set()))
        self.assertIn("phones", listings["111"]["raw"])
        # Второй проход отдаёт только идентификаторы (старый формат).
        parser_cian.collect_city_html(
            None, "Одинцово", listings, owners, seen, log=lambda *_: None,
            fetch=lambda *a: ([{"id": "111", "raw": {}}], set()))
        raw = listings["111"]["raw"]
        self.assertIn("phones", raw, "полный raw потерян после ID-only прогона")
        self.assertEqual(contacts.contacts_of({"raw": raw})[0], "+79878010367")
        self.assertEqual(listings["111"]["city"], "Одинцово")
        self.assertIn("geo", listings["222"]["raw"])
        # TASK.md п. 1: момент сбора ставится в обоих проходах (полный и ID-only).
        seen_at = datetime.fromisoformat(listings["111"]["last_seen"])
        self.assertIsNotNone(seen_at.tzinfo)
        self.assertLess(abs((datetime.now(timezone.utc) - seen_at).total_seconds()), 60)


class TestJsonToDbPipeline(unittest.TestCase):
    """json_to_db.py во временной папке: миграция + запись контактов."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="contacts_")
        os.makedirs(os.path.join(cls.tmp, "data"))
        cian_111 = make_cian_rec(
            111, isCalltrackingEnabled=True,
            phones=[{"countryCode": "7", "number": "9878010367"}],
            photos=[{"isDefault": True, "fullUrl": "https://img/1.jpg"}],
            geo={"userInput": "Саратов, улица Ленина, 1"},
            bargainTerms={"price": 4500000},
            totalArea=38.5, roomsCount=2, floorNumber=3, floorsCount=9,
            description="Продается квартира, нужна косметика.",
            isByHomeowner=True)
        # Момент сбора парсер ставит на уровне записи, не внутри оффера.
        cian_111["last_seen"] = "2026-12-01T10:00:00+00:00"
        payload = {"listings": {
            "111": cian_111,
            "222": make_cian_rec(222, geo={"userInput": "Саратов, улица Мира, 2"},
                                 bargainTerms={"price": 3000000}),
            "y_7209998588639391466": parser_yandex.extract(YANDEX_OFFER,
                                                           "Саратов"),
        }, "owners": []}
        store_path = os.path.join(cls.tmp, "data", "listings.json")
        with pathlib.Path(store_path).open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        con = sqlite3.connect(os.path.join(cls.tmp, "listings.db"))
        con.execute(OLD_TABLE_SQL)
        con.commit()
        con.close()
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        cls.out = subprocess.run([sys.executable, os.path.join(HERE,
                                                              "json_to_db.py")],
                                 cwd=cls.tmp, env=env,
                                 capture_output=True, text=True)
        cls.con = sqlite3.connect(os.path.join(cls.tmp, "listings.db"))

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_converter_succeeds(self):
        self.assertEqual(self.out.returncode, 0, self.out.stderr)

    def test_new_rows_have_verdict(self):
        rows = self.con.execute(
            "SELECT url, verdict FROM listings").fetchall()
        self.assertTrue(rows)
        for url, verdict in rows:
            self.assertIn(verdict, (1, 2, -1), url)

    def test_columns_added_to_old_db(self):
        cols = [r[1] for r in self.con.execute("PRAGMA table_info(listings)")]
        for name in ("phone", "phone_is_calltracking", "address", "photo_url"):
            self.assertIn(name, cols, "миграция не добавила колонку %s" % name)

    def _row(self, url):
        return self.con.execute(
            "SELECT phone, phone_is_calltracking, address, photo_url, "
            "price, title FROM listings WHERE url=?", (url,)).fetchone()

    def test_cian_row_filled(self):
        phone, ct, address, photo, price, title = self._row(
            "https://www.cian.ru/sale/flat/111/")
        self.assertEqual(phone, "+79878010367")
        self.assertEqual(ct, 1)
        self.assertEqual(address, "Саратов, улица Ленина, 1")
        self.assertEqual(photo, "https://img/1.jpg")
        self.assertEqual(price, 4500000.0)

    def test_cian_without_phone_gets_null(self):
        phone, ct, address, photo, price, _ = self._row(
            "https://www.cian.ru/sale/flat/222/")
        self.assertIsNone(phone)
        self.assertIsNone(ct)
        self.assertEqual(address, "Саратов, улица Мира, 2")
        self.assertIsNone(photo)

    def _enriched(self, url):
        return self.con.execute(
            "SELECT total_area, floor_number, floors_count, is_by_homeowner, "
            "is_calltracking_enabled, description_short, condition_notes "
            "FROM listings WHERE url=?", (url,)).fetchone()

    def test_enrich_is_filled_by_converter(self):
        """Фаза 4: обогащение идёт самим прогоном json_to_db, без ручного
        backfill_enrich. До фазы новые лоты стояли без площадей и описания."""
        cian = self._enriched("https://www.cian.ru/sale/flat/111/")
        self.assertEqual(cian[0], 38.5)
        self.assertEqual((cian[1], cian[2]), (3, 9))
        self.assertEqual(cian[3], 1)                 # isByHomeowner=True
        self.assertEqual(cian[4], 1)                 # isCalltrackingEnabled
        self.assertEqual(cian[5], "Продается квартира, нужна косметика.")
        self.assertIn("косметика", cian[6])
        # Яндекс: флаг собственника берётся из категории автора (OWNER).
        yandex = self._enriched("https://realty.yandex.ru/offer/7209998588639391466/")
        self.assertEqual(yandex[3], 1)
        self.assertEqual(yandex[0], 42.5)

    def test_last_seen_is_kept_when_json_dries_up(self):
        """TASK.md п. 1: пустой last_seen не затирает известное время."""
        self.assertEqual(self.con.execute(
            "SELECT last_seen FROM listings WHERE url=?",
            ("https://www.cian.ru/sale/flat/111/",)).fetchone()[0],
            "2026-12-01T10:00:00+00:00")

    def test_yandex_row_filled(self):
        phone, ct, address, photo, price, _ = self._row(
            "https://realty.yandex.ru/offer/7209998588639391466/")
        self.assertIsNone(phone)          # шифротекст Яндекса не трогаем
        self.assertIsNone(ct)
        self.assertEqual(address, "Россия, Саратов, улица Ленина, 1")
        self.assertEqual(photo,
                         "https://avatars.mds.yandex.net/get-abc/1/photo.jpg")
        self.assertEqual(price, 5000000.0)

    def test_rerun_keeps_contacts_when_json_dries_up(self):
        """Повторный прогон с пустым raw не затирает уже известные контакты.

        Цена/заголовок при пустом raw обнуляются по-старому — это прежнее
        поведение json_to_db, в эту задачу не входит; здесь проверяем только
        четыре колонки контактов.
        """
        empty = {"listings": {
            "111": {"city": "Саратов", "raw": {}},
            "222": {"city": "Саратов", "raw": {}},
        }, "owners": []}
        store_path = os.path.join(self.tmp, "data", "listings.json")
        with pathlib.Path(store_path).open("w", encoding="utf-8") as f:
            json.dump(empty, f, ensure_ascii=False)
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        res = subprocess.run([sys.executable, os.path.join(HERE,
                                                           "json_to_db.py")],
                             cwd=self.tmp, env=env,
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        phone, ct, address, photo, _, _ = self._row(
            "https://www.cian.ru/sale/flat/111/")
        self.assertEqual(phone, "+79878010367", "телефон затёрт пустым raw")
        self.assertEqual(ct, 1)
        self.assertEqual(address, "Саратов, улица Ленина, 1")
        self.assertEqual(photo, "https://img/1.jpg")
        # TASK.md п. 1: в «высохшей» записи last_seen нет — известное время живёт.
        self.assertEqual(self.con.execute(
            "SELECT last_seen FROM listings WHERE url=?",
            ("https://www.cian.ru/sale/flat/111/",)).fetchone()[0],
            "2026-12-01T10:00:00+00:00")
        # Обогащение тоже не обнуляется пустым raw.
        self.assertEqual(self._enriched(
            "https://www.cian.ru/sale/flat/111/")[0], 38.5)


class TestBackfill(unittest.TestCase):
    """backfill_contacts: только четыре колонки, price/title не трогаются."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="backfill_")
        self.db = os.path.join(self.tmp, "listings.db")
        self.con = sqlite3.connect(self.db)
        self.con.execute(db_schema._TABLE_SQL)
        self.con.execute(
            "INSERT INTO listings (url, city, title, price, source, phone, "
            "phone_is_calltracking, address, photo_url) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("https://www.cian.ru/sale/flat/111/", "Саратов",
             "Саратов, улица Ленина, 1", 4500000, "cian", None, None, None, None))
        self.con.execute(
            "INSERT INTO listings (url, city, title, price, source, phone, "
            "phone_is_calltracking, address, photo_url) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("https://www.cian.ru/sale/flat/555/", "Саратов",
             "Саратов, старый адрес", 1234567, "cian", "+79000000000", 0,
             "Саратов, старый адрес", "https://old/photo.jpg"))
        self.con.commit()
        self.listings = {
            "111": make_cian_rec(111, isCalltrackingEnabled=True,
                                 phones=[{"countryCode": "7",
                                          "number": "9878010367"}],
                                 photos=[{"isDefault": True,
                                          "fullUrl": "https://img/1.jpg"}],
                                 geo={"userInput": "Саратов, улица Ленина, 1"}),
            "555": {"city": "Саратов", "raw": {}},   # в JSON номера уже нет
            "999": make_cian_rec(999, geo={"userInput": "нет в базе"}),
        }

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _row(self, lid):
        return self.con.execute(
            "SELECT phone, phone_is_calltracking, address, photo_url, "
            "price, title FROM listings WHERE url=?",
            ("https://www.cian.ru/sale/flat/%s/" % lid,)).fetchone()

    def test_fills_contacts_only(self):
        written, matched, changed, would = backfill_contacts.backfill(
            self.con, self.listings)
        self.assertEqual(matched, 2)          # 999 в базе нет
        self.assertEqual(written, 1)          # 555 уже заполнен, менять нечего
        phone, ct, address, photo, price, title = self._row("111")
        self.assertEqual(phone, "+79878010367")
        self.assertEqual(ct, 1)
        self.assertEqual(address, "Саратов, улица Ленина, 1")
        self.assertEqual(photo, "https://img/1.jpg")
        self.assertEqual(price, 4500000)      # цену не трогаем
        self.assertEqual(title, "Саратов, улица Ленина, 1")   # заголовок не трогаем

    def test_existing_values_preserved(self):
        backfill_contacts.backfill(self.con, self.listings)
        phone, ct, address, photo, price, _ = self._row("555")
        self.assertEqual(phone, "+79000000000")   # пустой JSON не затирает
        self.assertEqual(ct, 0)
        self.assertEqual(address, "Саратов, старый адрес")
        self.assertEqual(photo, "https://old/photo.jpg")
        self.assertEqual(price, 1234567)

    def test_dry_run_writes_nothing(self):
        before = self._row("111")
        backfill_contacts.backfill(self.con, self.listings, dry_run=True)
        self.assertEqual(self._row("111"), before)
        self.assertIsNone(self._row("111")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
