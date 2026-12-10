# -*- coding: utf-8 -*-
"""Чужой каталог (10.12.2026): Москва под именем другого города, перепутанные
мегаполисы ЦИАН — защита на входе и чистка базы. Всё офлайн.

Запуск: python -m unittest test_foreign_catalog"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import cian_regions
import db_schema
import geo
import parser_cian
import parser_yandex
from scripts import clean_pollution

MSK = 587795   # rgid Москвы в гео-словаре Яндекса
# гео реальных страниц Яндекса (10.12.2026), лишние ключи убраны
PAGE_MOSKVA = {"name": "Москва", "type": "CITY", "rgid": MSK, "rgidMsk": MSK, "isMsk": True,
               "isInMO": True,
               "parents": [{"name": "Москва и МО", "type": "SUBJECT_FEDERATION"},
                           {"name": "Россия", "type": "COUNTRY"}]}
PAGE_ODINTSOVO = {"name": "Одинцово", "type": "CITY", "rgid": 594078, "rgidMsk": MSK,
                  "isMsk": False, "isInMO": True,
                  "parents": [{"name": "Городское поселение Одинцово", "type": "CITY"},
                              {"name": "Одинцовский городской округ",
                               "type": "SUBJECT_FEDERATION_DISTRICT"},
                              {"name": "Московская область", "type": "SUBJECT_FEDERATION"},
                              {"name": "Москва и МО", "type": "SUBJECT_FEDERATION"},
                              {"name": "Россия", "type": "COUNTRY"}]}


def cian_offer(oid, address, **extra):
    offer = {"id": oid, "geo": {"userInput": address},
             "bargainTerms": {"price": 5_000_000}, "isByHomeowner": True}
    offer.update(extra)
    return offer


def ya_offer(oid, address, rgid, category="OWNER"):
    """Оффер из состояния каталога Яндекса: в location.address населённого
    пункта часто нет, он есть в geocoderAddress; populatedRgid — отметка
    самого Яндекса, где лежит объявление."""
    return {"offerId": str(oid), "price": {"value": 5_000_000}, "area": {"value": 40.0},
            "roomsTotal": 2, "floorsOffered": [3], "floorsTotal": 9,
            "url": "/offer/%s/" % oid, "creationDate": "2026-12-09T10:00:00+03:00",
            "author": {"category": category, "agentName": "Иван"},
            "location": {"address": address.split(", ", 1)[-1],
                         "geocoderAddress": "Россия, " + address,
                         "rgid": rgid, "populatedRgid": rgid, "settlementRgid": rgid,
                         "subjectFederationName": "Москва и МО"}}


def ya_page(page_geo, offers):
    return "<script>window.INITIAL_STATE = %s;</script>" % json.dumps(
        {"geo": page_geo, "map": {"offers": {"points": offers}}}, ensure_ascii=False)


class TestLocality(unittest.TestCase):
    def test_real_address_formats(self):
        cases = [
            ("Россия, Московская область, городской округ Пушкинский, Ивантеевка, улица Толмачёва, 12", "Ивантеевка"),
            ("Россия, Москва, Новомосковский административный округ, район Коммунарка, Прокшинский проспект, 11", "Москва"),
            ("Москва г., Усачёва улица, 15А", "Москва"),
            (": Санкт-Петербург город", "Санкт-Петербург"),
            ("Казань городской округ, улица Разведчика Ахметова, 5", "Казань"),
            ("Россия, Республика Татарстан, Казань, Ново-Савиновский район, Меридианная улица, 24", "Казань"),
            ("посёлок городского типа Новоивановское, Западная улица", "Новоивановское"),
            ("обл. Свердловская г. Асбес", ""),
            ("улица Чистяковой", ""),
            ("Кутузовский проезд", ""),
            ("Россия, Московская область, городской округ Мытищи, Мытищи, ЖК Гранель Мытищи Ярославское шоссе", "Мытищи"),
        ]
        for address, place in cases:
            with self.subTest(address=address):
                self.assertEqual(geo.locality_of(address), place)

    def test_moscow_includes_its_districts(self):
        for address in ("Россия, Зеленоград, корпус 1201", "посёлок Коммунарка, Скандинавский бульвар, 9",
                        "Россия, Москва, ТиНАО, поселение Щаповское, деревня Гаврилово"):
            with self.subTest(address=address):
                self.assertEqual(geo.foreign_moscow(address, "Одинцово"), "Москва")

    def test_own_city_and_unknown_address_are_not_foreign(self):
        own = ["Россия, Москва, Ясеневая улица, 12к5", "Россия, Московская область, Одинцово, Триумфальная улица, 8",
               "Московская область", None, "", "село Лайково, микрорайон Город-Событие, 62"]
        for address in own:
            with self.subTest(address=address):
                self.assertEqual(geo.foreign_moscow(address, "Москва" if "Ясеневая" in str(address) else "Одинцово"), "")
                self.assertEqual(geo.foreign_hub(address, "Москва" if "Ясеневая" in str(address) else "Одинцово"), "")

    def test_other_hub_is_named_but_not_moscow(self):
        address = "Россия, Республика Татарстан, Казань, улица Николая Ершова, 66Б"
        self.assertEqual(geo.foreign_moscow(address, "Екатеринбург"), "")
        self.assertEqual(geo.foreign_hub(address, "Екатеринбург"), "Казань")
        self.assertEqual(geo.foreign_hub(address, "Казань"), "")


class TestCianRegions(unittest.TestCase):
    def test_metropolis_ids_are_the_verified_ones(self):
        # 10.12.2026: 4777 — Казань, 4659 — Асбест, 4821 — Красное Село
        self.assertEqual(cian_regions.KNOWN, {
            "Москва": 1, "Санкт-Петербург": 2, "Екатеринбург": 4743, "Казань": 4777,
            "Новосибирск": 4897, "Краснодар": 4820})
        stored = cian_regions.load()
        for city, rid in cian_regions.KNOWN.items():
            self.assertEqual(stored.get(city), rid, city)
        self.assertEqual(parser_cian.API_CITIES[2], ("Екатеринбург", 4743))
        self.assertEqual(parser_cian.API_CITIES[4], ("Новосибирск", 4897))

    def test_region_is_confirmed_by_offer_addresses_not_by_crumbs(self):
        kazan = [cian_offer(n, "Россия, Республика Татарстан, Казань, улица Николая Ершова, %d" % n)
                 for n in range(5)]
        mine, foreign, top = cian_regions.offers_in_city(kazan, "Екатеринбург")
        self.assertEqual((mine, foreign, top), (0, 5, "Казань"))
        mine, foreign, top = cian_regions.offers_in_city(kazan, "Казань")
        self.assertEqual((mine, foreign), (5, 0))
        # хлебные крошки Асбеста называют Екатеринбург — адреса не подтверждают
        asbest = [cian_offer(n, "Россия, Свердловская область, Асбест, улица Мира, %d" % n)
                  for n in range(4)]
        mine, foreign, top = cian_regions.offers_in_city(asbest, "Екатеринбург")
        self.assertEqual((mine, foreign, top), (0, 0, "Асбест"))


class TestCianGuard(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(parser_cian, "pause", lambda *a, **k: None))
        self.lines = []

    def test_foreign_offer_is_skipped_and_reported(self):
        offers = [cian_offer(1, "Россия, Московская область, Одинцово, Триумфальная улица, 8"),
                  cian_offer(2, "Россия, Москва, Пятницкое шоссе, 56Б"),
                  {"id": ""}, "мусор"]
        kept, foreign_catalog = parser_cian.own_offers(offers, "Одинцово", "Одинцово (api)", self.lines.append)
        self.assertEqual([o["id"] for o in kept], [1, ""])
        self.assertFalse(foreign_catalog)
        self.assertEqual(self.lines, ["[ОЧИСТКА] Одинцово (api): пропущено чужих объявлений — 1 (Москва: 1)"])

    def test_foreign_catalog_is_not_stored_at_all(self):
        # id «Екатеринбурга» отдавал Казань: адреса казанские или скрытые
        offers = [cian_offer(1, "Россия, Республика Татарстан, Казань, улица Абсалямова, 37"),
                  cian_offer(2, "Республика Татарстан"),
                  cian_offer(3, "Россия, Екатеринбург, улица Малышева, 50"),
                  cian_offer(4, "Россия, Республика Татарстан, Казань, улица Лево-Булачная, 46"),
                  cian_offer(5, "Россия, Республика Татарстан, Казань, Меридианная улица, 24")]
        kept, foreign_catalog = parser_cian.own_offers(offers, "Екатеринбург", "Екатеринбург", self.lines.append)
        self.assertEqual((kept, foreign_catalog), ([], True))
        self.assertIn("регион отдаёт чужой каталог — Казань (3 из 5)", self.lines[0])

    def test_wrong_region_city_collects_nothing_and_is_done(self):
        kazan = [cian_offer(n, "Россия, Республика Татарстан, Казань, улица Николаева, %d" % n)
                 for n in range(6)]
        listings, owners, seen, lines = {}, {}, set(), []
        result = parser_cian.collect_city_api(
            None, "Екатеринбург", 4777, listings, owners, seen, log=lines.append,
            fetch=lambda sess, body, label: kazan)
        self.assertEqual(result, (0, 0))
        self.assertEqual((listings, owners, seen), ({}, {}, set()))
        self.assertIn("проверьте id региона", lines[0])

    def test_city_collection_keeps_only_own_offers(self):
        page = [cian_offer(1, "Россия, Московская область, Одинцово, Белорусская улица, 13"),
                cian_offer(2, "Россия, Москва, улица Ракетчиков, 6")]
        listings, owners, seen, lines = {}, {}, set(), []
        result = parser_cian.collect_city_api(
            None, "Одинцово", 175578, listings, owners, seen, log=lines.append,
            fetch=lambda sess, body, label: page)
        self.assertEqual(result, (2, 1))
        self.assertEqual(list(listings), ["1"])
        self.assertEqual(lines[-1], "[OK] Одинцово (api): найдено=2, новых=1")

    def test_moscow_keeps_moscow(self):
        offers = [cian_offer(1, "Россия, Москва, Ясеневая улица, 12к5")]
        kept, foreign_catalog = parser_cian.own_offers(offers, "Москва", "Москва")
        self.assertEqual((kept, foreign_catalog), (offers, False))

    def test_html_subdomain_redirected_to_moscow_is_skipped(self):
        class Resp:
            status_code = 200
            url = "https://www.cian.ru/kupit-kvartiru/?p=1"
            text = '<a href="/sale/flat/111/"></a>'

        class Session:
            def get(self, url, timeout=None):
                return Resp()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            items, owner_ids = parser_cian.fetch_city_html(Session(), "ivanteevka", 1, "Ивантеевка (html)")
        self.assertEqual((items, owner_ids), ([], set()))
        self.assertIn("поддомен отдаёт чужой каталог", out.getvalue())

        class SameUrl(Resp):
            url = "https://ivanteevka.cian.ru/kupit-kvartiru/?p=1"

        class OwnSession:
            def get(self, url, timeout=None):
                return SameUrl()

        with contextlib.redirect_stdout(io.StringIO()):
            items, _ = parser_cian.fetch_city_html(OwnSession(), "ivanteevka", 1, "Ивантеевка (html)")
        self.assertEqual([item["id"] for item in items], ["111"])

    def test_hot_city_first_and_the_rest_rotate_by_batches(self):
        cities = ["Саратов"] + ["город %d" % n for n in range(20)] + ["Одинцово"]
        first = parser_cian.collect_order(cities, now=2_000_000_000.0)
        self.assertEqual(first[0], "Одинцово")
        self.assertEqual(sorted(first), sorted(cities))
        # порция прогона — 16 городов; за столько прогонов, сколько порций,
        # выходят все (порция сдвигается раз в 6 часов)
        for batch, runs in ((8, 3), (parser_cian.STANDALONE_BATCH, 2)):
            seen = set()
            for run in range(runs):
                seen.update(parser_cian.collect_order(
                    cities, now=2_000_000_000.0 + run * 21600, batch=batch)[:1 + batch])
            with self.subTest(batch=batch):
                self.assertEqual(seen, set(cities))
        self.assertEqual(parser_cian.STANDALONE_BATCH, 16)


class FakeResp:
    def __init__(self, text, url):
        self.status_code = 200
        self.headers = {}
        self.text = text
        self.url = url


class TestYandexGuard(unittest.TestCase):
    def setUp(self):
        self.pages = {}
        self.enterContext(mock.patch.object(
            parser_yandex, "make_session",
            lambda *a, **k: type("S", (), {"headers": {}, "get": lambda self, url, timeout=None: None})()))
        self.enterContext(mock.patch.object(parser_yandex, "pause", lambda *a, **k: None))

        def fetch(getter, url, timeout=None):
            slug = url.split("realty.yandex.ru/")[1].split("/")[0]
            page = self.pages[slug]
            return FakeResp(page[0], "https://realty.yandex.ru/%s/kupit/kvartira/?sort=DATE_DESC" % page[1])

        self.enterContext(mock.patch.object(parser_yandex, "fetch_with_backoff", fetch))
        self.lines = []

    def collect(self, city, slug, page):
        self.pages[slug] = page
        data = {"listings": {}, "owners": []}
        stats = {}
        with contextlib.redirect_stdout(io.StringIO()):
            parser_yandex.collect_cities([city], data, log=self.lines.append, stats=stats)
        return data, stats

    def test_moscow_page_for_another_city_is_not_stored(self):
        # так Яндекс отвечает на слог Старой Купавны: редирект на /moskva/
        offers = [ya_offer(n, "Россия, Москва, %s, %d" % (street, n), MSK)
                  for n, street in enumerate(("улица Обручева", "Трёхпрудный переулок", "Ясеневая улица"), 1)]
        data, stats = self.collect("Старая Купавна", "staraya-kupavna", (ya_page(PAGE_MOSKVA, offers), "moskva"))
        self.assertEqual(data["listings"], {})
        self.assertEqual(stats.get("foreign_pages"), 2)
        self.assertIn("[БЛОК] Старая Купавна (обычные): Яндекс перенаправил на каталог Москвы", self.lines[0])

    def test_moscow_page_is_still_moscow(self):
        offers = [ya_offer(1, "Россия, Москва, Ясеневая улица, 12к5", MSK)]
        data, stats = self.collect("Москва", "moskva", (ya_page(PAGE_MOSKVA, offers), "moskva"))
        self.assertEqual(list(data["listings"]), ["y_1"])
        self.assertNotIn("foreign_pages", stats)

    def test_moscow_offers_inside_an_oblast_catalog_are_skipped(self):
        lyubercy = 596066
        offers = [ya_offer(1, "Россия, Московская область, Люберцы, Октябрьский проспект, 1", lyubercy),
                  ya_offer(2, "Россия, Москва, Жулебинский бульвар, 5", MSK),      # сам Яндекс: Москва
                  ya_offer(3, "Россия, Московская область, Люберцы, улица Кирова, 12", lyubercy),
                  ya_offer(4, "Россия, Зеленоград, корпус 1201", None)]            # только адрес говорит
        page_geo = dict(PAGE_ODINTSOVO, name="Люберцы", rgid=lyubercy)
        data, stats = self.collect("Люберцы", "lyubertsy", (ya_page(page_geo, offers), "lyubertsy"))
        self.assertEqual(sorted(data["listings"]), ["y_1", "y_3"])
        self.assertEqual({rec["city"] for rec in data["listings"].values()}, {"Люберцы"})
        self.assertEqual(stats.get("foreign"), 4)   # по два на каждую из двух страниц
        self.assertIn("[ОЧИСТКА] Люберцы (обычные): пропущено московских объявлений — 2", self.lines)

    def test_oblast_city_page_is_own(self):
        offers = [ya_offer(1, "Россия, Московская область, Одинцово, улица Ракетчиков, 6", 594078),
                  ya_offer(2, "Россия, Московская область, Одинцовский городской округ, село Лайково, улица Садовая, 1", 594078)]
        data, stats = self.collect("Одинцово", "odintsovo", (ya_page(PAGE_ODINTSOVO, offers), "odintsovo"))
        self.assertEqual(sorted(data["listings"]), ["y_1", "y_2"])
        self.assertEqual(stats.get("foreign"), None)
        self.assertFalse([line for line in self.lines if "[ОЧИСТКА]" in line or "[БЛОК]" in line], self.lines)

    def test_page_of_another_subject_is_foreign_for_an_oblast_city(self):
        # «Юбилейный» одно время был Калугой
        kaluga = {"name": "Калуга", "type": "CITY", "rgid": 555, "rgidMsk": MSK, "isMsk": False,
                  "parents": [{"name": "Калужская область", "type": "SUBJECT_FEDERATION"},
                              {"name": "Россия", "type": "COUNTRY"}]}
        offers = [ya_offer(1, "Россия, Калужская область, Калуга, улица Ленина, 1", 555)]
        slug = parser_yandex.slug_for("Юбилейный")
        data, _ = self.collect("Юбилейный", slug, (ya_page(kaluga, offers), slug))
        self.assertEqual(data["listings"], {})
        self.assertIn("каталог принадлежит субъекту «калужская область»", self.lines[0])

    def test_state_without_geo_decides_by_url_only(self):
        # состояния без гео: остаётся перенаправление; московское объявление
        # узнаёт и отметка Яндекса (populatedRgid), и адрес
        moscow = ya_offer(1, "Россия, Москва, Ясеневая улица, 12к5", MSK)
        kaluga = ya_offer(2, "Россия, Калужская область, Калуга, улица Ленина, 1", 555)
        slug = parser_yandex.slug_for("Юбилейный")
        html = "<script>window.INITIAL_STATE = %s;</script>" % json.dumps(
            {"map": {"offers": {"points": [moscow]}}})
        data, stats = self.collect("Юбилейный", slug, (html, "moskva"))
        self.assertEqual(data["listings"], {})
        self.assertEqual(stats.get("foreign_pages"), 2)
        html = "<script>window.INITIAL_STATE = %s;</script>" % json.dumps(
            {"map": {"offers": {"points": [moscow, kaluga]}}})
        data, stats = self.collect("Юбилейный", slug, (html, slug))
        self.assertEqual(list(data["listings"]), ["y_2"])
        self.assertEqual(stats.get("foreign"), 2)


class TestCleanPollution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = os.path.join(self.tmp, "listings.db")
        self.store = os.path.join(self.tmp, "data", "listings.json")
        os.makedirs(os.path.dirname(self.store))
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        rows = [
            ("https://www.cian.ru/sale/flat/1/", "Одинцово", "Россия, Московская область, Одинцово, Триумфальная улица, 8", 1, "cian"),
            ("https://www.cian.ru/sale/flat/2/", "Москва", "Россия, Москва, Ясеневая улица, 12к5", 1, "cian"),
            ("https://www.cian.ru/sale/flat/3/", "Ивантеевка", "Россия, Москва, улица Обручева, 28к8", 2, "cian"),
            ("https://www.cian.ru/sale/flat/4/", "Ивантеевка", None, -1, "cian"),
            ("https://realty.yandex.ru/offer/5/", "Старая Купавна", None, -1, "yandex"),
            ("https://www.cian.ru/sale/flat/6/", "Екатеринбург", "Россия, Республика Татарстан, Казань, улица Абсалямова, 37", 2, "cian"),
            ("https://www.cian.ru/sale/flat/6b/", "Екатеринбург", "Россия, Свердловская область, Екатеринбург, улица Малышева, 50", 2, "cian"),
        ]
        conn.executemany("INSERT INTO listings (url, city, address, verdict, source) VALUES (?,?,?,?,?)", rows)
        conn.executemany(
            "INSERT INTO price_history (listing_id, price, captured_at) VALUES (?,?,?)",
            [(rows[2][0], 1, "2026-12-01"), (rows[0][0], 1, "2026-12-01")])
        conn.executemany(
            "INSERT INTO notify_queue (url, category, chat_id, created_at) VALUES (?,?,?,?)",
            [(rows[2][0], "1-комн", "", "2026-12-01")])
        conn.commit()
        conn.close()
        self.records = {
            "3": {"city": "Ивантеевка", "raw": {"geo": {"userInput": "Россия, Москва, улица Обручева, 28к8"}}},
            "4": {"city": "Ивантеевка", "raw": {}},
            "y_5": {"city": "Старая Купавна", "source": "yandex",
                     "url": "https://realty.yandex.ru/offer/5/",
                     "raw": {"geocoderAddress": "Россия, Москва, бульвар Яна Райниса, 24к2"}},
            "6": {"city": "Екатеринбург", "raw": {"geo": {"userInput": "Россия, Республика Татарстан, Казань, улица Абсалямова, 37"}}},
            "6b": {"city": "Екатеринбург", "raw": {}},
            "7": {"city": "Люберцы", "raw": {"geo": {"userInput": "Россия, Московская область, Люберцы, Октябрьский проспект, 1"}}},
        }
        pathlib.Path(self.store).write_text(
            json.dumps({"listings": self.records, "owners": ["3", "6", "7"]}),
            encoding="utf-8")

    def run_clean(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = clean_pollution.main(
                ["--db", self.db, "--store", self.store, "--backup-dir",
                 os.path.join(self.tmp, "backups")] + list(flags))
        return code, out.getvalue()

    def urls(self):
        conn = sqlite3.connect(self.db)
        rows = conn.execute("SELECT url, city FROM listings ORDER BY url").fetchall()
        linked = conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] \
            + conn.execute("SELECT COUNT(*) FROM notify_queue").fetchone()[0]
        conn.close()
        with open(self.store, encoding="utf-8") as handle:
            data = json.load(handle)
        return rows, linked, data

    def test_dry_run_changes_nothing(self):
        code, out = self.run_clean()
        self.assertEqual(code, 0)
        self.assertIn("режим: DRY-RUN", out)
        self.assertIn("итого: 2", out)   # московский лот в базе и он же в буфере (под другим городом)
        self.assertIn("Екатеринбург -> Казань: 1", out)
        rows, linked, data = self.urls()
        self.assertEqual(len(rows), 7)
        self.assertEqual(linked, 3)
        self.assertEqual(data["listings"], self.records)

    def test_apply_removes_moscow_everywhere_and_relabels(self):
        code, out = self.run_clean("--apply")
        self.assertEqual(code, 0)
        rows, linked, data = self.urls()
        # ушли: московский лот под Ивантеевкой (адрес в базе), он же под Старой
        # Купавной (адрес только в буфере); остались: свои, Москва и лот без адреса
        self.assertEqual(sorted(rows), sorted([
            ("https://www.cian.ru/sale/flat/1/", "Одинцово"),
            ("https://www.cian.ru/sale/flat/2/", "Москва"),
            ("https://www.cian.ru/sale/flat/4/", "Ивантеевка"),
            ("https://www.cian.ru/sale/flat/6/", "Казань"),
            ("https://www.cian.ru/sale/flat/6b/", "Екатеринбург"),
        ]))
        self.assertEqual(linked, 1)   # история цены и очередь московского лота ушли вместе с ним
        self.assertEqual(sorted(data["listings"]), ["4", "6", "6b", "7"])
        self.assertEqual(data["listings"]["6"]["city"], "Казань")
        self.assertEqual(data["owners"], ["6", "7"])
        backups = os.listdir(os.path.join(self.tmp, "backups"))
        self.assertEqual(len(backups), 2)   # копия базы и сжатая копия буфера
        self.assertIn("база: удалено лотов 2", out)
        self.assertIn("буфер: удалено записей 2 (меток собственника 1), переименовано 1", out)

    def test_second_run_has_nothing_to_do(self):
        self.run_clean("--apply", "--no-backup")
        code, out = self.run_clean("--apply")
        self.assertEqual(code, 0)
        self.assertIn("запись не нужна", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
