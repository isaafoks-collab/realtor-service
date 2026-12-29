# -*- coding: utf-8 -*-
"""Публичная карточка Росреестра (29.12.2026, блок 4.3 и 4.5): корень и его
отпечаток, разбор карточек НСПД, поиск по адресу и по кадастровому номеру,
сверка площади, кэш object_checks. Сети нет — запросы подменяются.

Запуск: python -m unittest test_rosreestr"""
import copy
import datetime
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import db_schema
import rosreestr

PREMISE = {"category": 37163, "categoryName": "Помещения", "score": 0, "options": {
    "area": 76.7, "cad_number": "77:05:0007007:4926", "cancel_date": None,
    "common_data_status": "Ранее учтенный", "cost_index": 212482.31,
    "cost_value": 16297393.18, "floor": ["14/Этаж"], "ownership_type": "Частная",
    "params_type": "Квартира", "parent_cad_number": "77:05:0007007:1045",
    "purpose": "Жилое", "registration_date": "2012-05-26T00:00:00Z",
    "readable_address": "г. Москва, ул. Красного Маяка, д. 22 к. 2, кв. 187"}}
BUILDING = {"category": 36369, "categoryName": "Здания", "score": 0, "options": {
    "cad_num": "77:05:0007007:1045", "cost_value": 2909417285.99,
    "cost_index": 101343.41, "floors": "19", "purpose": "Многоквартирный дом",
    "readable_address": "г. Москва, ул. Красного Маяка, д. 22 к. 2",
    "year_commisioning": "2016", "materials": "Смешанные"}}
OTHER_PREMISE = {"category": 37163, "categoryName": "Помещения", "score": 19, "options": {
    "area": 320.5, "cad_number": "50:20:0070227:11125", "cost_value": 32480562.91,
    "common_data_status": "Учтенный", "floor": ["18/Технический этаж"],
    "params_type": None, "purpose": "Нежилое", "parent_cad_number": "50:20:0070227:10894",
    "registration_date": "2016-11-03 00:00:00",
    "readable_address": "Московская область, г. Одинцово, ул. Триумфальная, д. 10"}}
FLAT_PREMISE = {"category": 37163, "categoryName": "Помещения", "score": None, "options": {
    "area": 83.7, "cad_number": "50:20:0070227:11136", "cost_value": 8730135.99,
    "cost_index": 104302.7, "common_data_status": "Учтенный", "floor": ["11/Этаж"],
    "params_type": "Квартира", "purpose": "Жилое", "ownership_type": "Частная",
    "parent_cad_number": "50:20:0070227:10894", "registration_date": "2016-11-03T00:00:00Z",
    "cancel_date": None,
    "readable_address": "Московская область, г. Одинцово, ул. Триумфальная, д. 10, кв. 50"}}
ODIN_BUILDING = {"category": 36369, "categoryName": "Здания", "score": 0, "options": {
    "cad_num": "50:20:0070227:10894", "cost_value": 2909417285.99,
    "cost_index": 101343.41, "floors": "19", "purpose": "Многоквартирный дом",
    "year_commisioning": "2016", "materials": "Смешанные",
    "readable_address": "Московская область, г. Одинцово, ул. Триумфальная, д. 10"}}

ADDRESS = "Россия, Московская область, Одинцово, ул. Триумфальная, 10"
QUERY_ADDRESS = "Московская область, Одинцово, ул. Триумфальная, 10"


def fake_services(table, calls):
    """nspd и lk, отвечающие по таблице {запрос: ответ}; нет запроса — пусто."""
    def nspd(query):
        calls.append(("nspd", query))
        answer = table.get(query)
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer or [])

    def lk(term):
        calls.append(("lk", term))
        answer = table.get("lk:" + term)
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer or [])

    return nspd, lk


class RootCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rosreestr_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_shipped_root_matches_the_pinned_fingerprint(self):
        self.assertTrue(rosreestr.root_ok())
        pem = pathlib.Path(rosreestr.RU_ROOT_FILE).read_bytes()
        self.assertEqual(rosreestr.der_fingerprint(pem), rosreestr.RU_ROOT_SHA256)
        self.assertEqual(rosreestr.RU_ROOT_SHA256,
                         "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31")

    def test_changed_or_missing_root_is_rejected(self):
        pem = pathlib.Path(rosreestr.RU_ROOT_FILE).read_bytes()
        # подменяем первый символ второй строки тела: сертификат уже другой
        lines = pem.split(b"\n")
        body_line = next(index for index, line in enumerate(lines) if index > 1 and line.strip())
        lines[body_line] = (b"B" if lines[body_line][:1] != b"B" else b"C") + lines[body_line][1:]
        other = pathlib.Path(self.tmp) / "root.pem"
        other.write_bytes(b"\n".join(lines))
        self.assertNotEqual(rosreestr.der_fingerprint(other.read_bytes()),
                            rosreestr.der_fingerprint(pem))
        with mock.patch.object(rosreestr, "RU_ROOT_FILE", str(other)):
            self.assertFalse(rosreestr.root_ok())
            with self.assertRaises(rosreestr.RosreestrError):
                rosreestr.nspd_bundle(os.path.join(self.tmp, "data"))
        with mock.patch.object(rosreestr, "RU_ROOT_FILE", os.path.join(self.tmp, "no.pem")):
            self.assertFalse(rosreestr.root_ok())
        self.assertEqual(rosreestr.der_fingerprint(b"not a certificate"), "")

    def test_bundle_is_project_bundle_plus_root_and_is_rebuilt_only_on_change(self):
        base = pathlib.Path(self.tmp) / "ca.pem"
        base.write_bytes(b"-----BEGIN CERTIFICATE-----\nbase\n-----END CERTIFICATE-----")
        data = os.path.join(self.tmp, "data")
        with mock.patch.object(rosreestr.httpclient, "_ca_path", return_value=str(base)):
            path = rosreestr.nspd_bundle(data)
            body = pathlib.Path(path).read_bytes()
            self.assertTrue(body.startswith(base.read_bytes() + b"\n"))
            self.assertEqual(body[len(base.read_bytes()) + 1:].strip(),
                             pathlib.Path(rosreestr.RU_ROOT_FILE).read_bytes().strip())
            first = pathlib.Path(path).stat().st_mtime_ns
            self.assertEqual(rosreestr.nspd_bundle(data), path)
            self.assertEqual(pathlib.Path(path).stat().st_mtime_ns, first)
        self.assertEqual(sorted(os.listdir(data)), ["ca-nspd.pem"])

    def test_session_for_nspd_trusts_the_bundle_and_nothing_else(self):
        base = pathlib.Path(self.tmp) / "ca.pem"
        base.write_bytes(b"base")
        data = os.path.join(self.tmp, "data")
        seen = {}

        class FakeSession:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        with mock.patch.object(rosreestr.httpclient, "_ca_path", return_value=str(base)), \
                mock.patch.object(rosreestr.httpclient.requests, "Session", FakeSession):
            rosreestr.nspd_session(data)
        self.assertEqual(seen.get("impersonate"), "chrome")
        bundle = list(seen["curl_options"].values())[0]
        self.assertTrue(bundle.decode().endswith("ca-nspd.pem"))
        self.assertEqual(rosreestr.NSPD_HOST, "nspd.gov.ru")
        self.assertTrue(rosreestr.NSPD_SEARCH.startswith("https://nspd.gov.ru/"))
        self.assertTrue(rosreestr.LK_SEARCH.startswith("https://lk.rosreestr.ru/"))


class ParseCase(unittest.TestCase):
    def test_premise_card(self):
        card = rosreestr.parse_premise(PREMISE["options"])
        self.assertEqual(card["kind"], "premise")
        self.assertEqual(card["cadnum"], "77:05:0007007:4926")
        self.assertEqual(card["area"], 76.7)
        self.assertEqual(card["cost_value"], 16297393.18)
        self.assertEqual(card["floor"], "14/Этаж")
        self.assertEqual(card["registration_date"], "2012-05-26")
        self.assertEqual(card["cancel_date"], "")
        self.assertEqual(card["type"], "Квартира")
        self.assertEqual(rosreestr.parse_premise(OTHER_PREMISE["options"])["registration_date"],
                         "2016-11-03")
        self.assertEqual(rosreestr.parse_premise(None)["area"], None)

    def test_building_card(self):
        card = rosreestr.parse_building(BUILDING["options"])
        self.assertEqual((card["kind"], card["cadnum"], card["floors"], card["year"]),
                         ("building", "77:05:0007007:1045", "19", "2016"))
        self.assertEqual(card["cost_value"], 2909417285.99)
        self.assertIsNone(rosreestr.pick_building([PREMISE]))
        self.assertIsNone(rosreestr.pick_premise([BUILDING]))

    def test_premise_is_taken_only_when_the_flat_matches(self):
        card = rosreestr.parse_premise(FLAT_PREMISE["options"])
        self.assertTrue(rosreestr.premise_is_flat(card, "50"))
        self.assertFalse(rosreestr.premise_is_flat(card, "51"))
        # сервис нашёл дом, а не квартиру: первое помещение дома — чужое
        features = [BUILDING, OTHER_PREMISE, FLAT_PREMISE]
        self.assertEqual(rosreestr.pick_premise(features, "50")["cadnum"],
                         "50:20:0070227:11136")
        self.assertIsNone(rosreestr.pick_premise([BUILDING, OTHER_PREMISE], "50"))
        # без номера — квартира предпочтительнее нежилого помещения
        self.assertEqual(rosreestr.pick_premise([OTHER_PREMISE, FLAT_PREMISE])["cadnum"],
                         "50:20:0070227:11136")

    def test_address_flat_and_cadnum_normalisation(self):
        self.assertEqual(rosreestr.normalize_address("  Россия,  Одинцово,\n ул. Можайская, 7 "),
                         "Одинцово, ул. Можайская, 7")
        self.assertEqual(rosreestr.normalize_address(None), "")
        self.assertEqual(rosreestr.normalize_flat(" 12А "), "12а")
        for bad in ("", None, "12/3", "кв. 12", "123456", "<script>"):
            self.assertIsNone(rosreestr.normalize_flat(bad))
        self.assertEqual(rosreestr.valid_cadnum(" 50:20:0070227:11136 "), "50:20:0070227:11136")
        for bad in ("", None, "50-20-7", "77:05:0007007:1045'; DROP TABLE x", "1:2:3:4"):
            self.assertIsNone(rosreestr.valid_cadnum(bad))
        self.assertEqual(rosreestr.floor_of("11/Этаж"), 11)
        self.assertIsNone(rosreestr.floor_of(""))

    def test_area_and_floor_checks(self):
        self.assertEqual(rosreestr.area_check(54, 54.3)["status"], "match")
        self.assertEqual(rosreestr.area_check(54, 54.3)["diff"], 0.3)
        big = rosreestr.area_check(54, 62.1)
        self.assertEqual((big["status"], big["diff"]), ("mismatch", 8.1))
        self.assertEqual(rosreestr.area_check(120, 122.4)["status"], "match")   # 2 % > 0,6 м²
        self.assertEqual(rosreestr.area_check(120, 122.5)["status"], "mismatch")
        self.assertEqual(rosreestr.area_check(None, 62.1)["status"], "unknown")
        self.assertEqual(rosreestr.area_check(54, "площадь не указана")["status"], "unknown")
        self.assertEqual(rosreestr.compare(3, 3)["status"], "match")
        self.assertEqual(rosreestr.compare(3, 4)["status"], "mismatch")
        self.assertEqual(rosreestr.compare(None, 4)["status"], "unknown")


class LookupCase(unittest.TestCase):
    def test_flat_and_building_by_parent(self):
        calls = []
        nspd, lk = fake_services({
            QUERY_ADDRESS + ", кв. 50": [FLAT_PREMISE],
            "50:20:0070227:10894": [ODIN_BUILDING]}, calls)
        out = rosreestr.lookup(ADDRESS, "50", nspd=nspd, lk=lk)
        self.assertEqual(out["premise"]["cadnum"], "50:20:0070227:11136")
        self.assertEqual(out["building"]["cadnum"], "50:20:0070227:10894")
        self.assertEqual(out["source"], "nspd")
        self.assertEqual(out["note"], "")
        self.assertEqual(calls, [("nspd", QUERY_ADDRESS + ", кв. 50"),
                                 ("nspd", "50:20:0070227:10894")])

    def test_building_only_when_no_flat(self):
        calls = []
        nspd, lk = fake_services({QUERY_ADDRESS: [BUILDING, PREMISE, OTHER_PREMISE]}, calls)
        out = rosreestr.lookup(ADDRESS, None, nspd=nspd, lk=lk)
        self.assertIsNone(out["premise"])
        self.assertEqual(out["building"]["cadnum"], "77:05:0007007:1045")
        self.assertEqual(calls, [("nspd", QUERY_ADDRESS)])

    def test_cadnum_from_the_listing_beats_the_address(self):
        calls = []
        nspd, lk = fake_services({
            "50:20:0070227:11136": [FLAT_PREMISE],
            "50:20:0070227:10894": [ODIN_BUILDING]}, calls)
        out = rosreestr.lookup("адрес неточный", None, nspd=nspd, lk=lk,
                               cadnum=" 50:20:0070227:11136 ")
        self.assertEqual(out["premise"]["cadnum"], "50:20:0070227:11136")
        self.assertEqual(out["cadnum"], "50:20:0070227:11136")
        self.assertEqual(calls, [("nspd", "50:20:0070227:11136"),
                                 ("nspd", "50:20:0070227:10894")])

    def test_other_flat_in_answer_is_not_taken_address_search_falls_back(self):
        calls = []
        nspd, lk = fake_services({
            QUERY_ADDRESS + ", кв. 51": [ODIN_BUILDING, OTHER_PREMISE, FLAT_PREMISE],
            QUERY_ADDRESS: [ODIN_BUILDING],
            "lk:" + QUERY_ADDRESS + ", кв. 51": [
                {"cadnum": "50:20:0070227:9999", "full_name": "кв. 51", "type": "FLAT"}]}, calls)
        out = rosreestr.lookup(ADDRESS, "51", nspd=nspd, lk=lk)
        self.assertIsNone(out["premise"])
        self.assertEqual(out["candidates"][0]["cadnum"], "50:20:0070227:9999")
        self.assertEqual(out["source"], "lk")
        self.assertIn("не нашёл квартиру 51", out["note"])
        self.assertEqual(out["building"]["cadnum"], "50:20:0070227:10894")

    def test_nspd_down_still_gives_cadastral_numbers(self):
        calls = []
        nspd, lk = fake_services({
            "lk:" + QUERY_ADDRESS + ", кв. 50": [
                {"cadnum": "50:20:0070227:11136", "full_name": "кв. 50", "type": "FLAT"}]},
            calls)
        table_down = rosreestr.RosreestrError("CertificateVerifyError")

        def down(query):
            calls.append(("nspd", query))
            raise table_down

        out = rosreestr.lookup(ADDRESS, "50", nspd=down, lk=lk)
        self.assertIsNone(out["premise"])
        self.assertIsNone(out["building"])
        self.assertEqual(out["candidates"][0]["cadnum"], "50:20:0070227:11136")
        self.assertEqual(out["note"], "НСПД: CertificateVerifyError")
        self.assertIn(("lk", QUERY_ADDRESS + ", кв. 50"), calls)
        # дом тоже искали — тем же упавшим сервисом, ошибка в note одна
        self.assertEqual(calls[-1], ("nspd", QUERY_ADDRESS))

    def test_nothing_found_says_so(self):
        calls = []
        nspd, lk = fake_services({}, calls)
        out = rosreestr.lookup(ADDRESS, None, nspd=nspd, lk=lk)
        self.assertEqual(out["note"], "Росреестр не нашёл объект по этому адресу. Попробуйте номер квартиры")
        out = rosreestr.lookup(ADDRESS, "50", nspd=nspd, lk=lk)
        self.assertIn("не нашёл квартиру 50", out["note"])
        self.assertIn("Уточните номер квартиры", out["note"])


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rosreestr_cache_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = os.path.join(self.tmp, "listings.db")
        conn = sqlite3.connect(self.db)
        db_schema.ensure(conn)
        conn.close()
        self.calls = []
        self.now = datetime.datetime(2026, 12, 29, 19, 0, tzinfo=datetime.timezone.utc)
        self.table = {QUERY_ADDRESS + ", кв. 50": [FLAT_PREMISE],
                      "50:20:0070227:10894": [ODIN_BUILDING]}

    def check(self, **kwargs):
        nspd, lk = fake_services(self.table, self.calls)
        return rosreestr.check(self.db, ADDRESS, "50", declared_area=83.7,
                               declared_floor=11, now=self.now, nspd=nspd, lk=lk, **kwargs)

    def test_second_check_reads_the_cache_refresh_asks_again(self):
        first = self.check()
        self.assertEqual(first["area"]["status"], "match")
        self.assertEqual(first["floor"]["status"], "match")
        self.assertEqual(len(self.calls), 2)
        second = self.check()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(second["premise"]["cadnum"], first["premise"]["cadnum"])
        self.assertEqual(rosreestr.cache_key(ADDRESS, "50"), "flat:%s|50" % QUERY_ADDRESS)
        self.assertIsNotNone(rosreestr.cached(
            self.db, "flat:%s|50" % QUERY_ADDRESS, now=self.now))
        self.check(refresh=True)
        self.assertEqual(len(self.calls), 4)

    def test_expired_card_is_requested_again_and_nothing_is_not_cached(self):
        self.check()
        self.now += datetime.timedelta(days=rosreestr.CACHE_DAYS + 1)
        self.assertIsNone(rosreestr.cached(self.db, "flat:%s|50" % QUERY_ADDRESS, now=self.now))
        self.check()
        self.assertEqual(len(self.calls), 4)
        self.table.clear()
        self.calls.clear()
        nspd, lk = fake_services({}, self.calls)
        empty = rosreestr.check(self.db, ADDRESS, "77", nspd=nspd, lk=lk, now=self.now)
        self.assertIsNone(empty["premise"])
        self.assertEqual(rosreestr.cache_key(ADDRESS, "77"), "flat:%s|77" % QUERY_ADDRESS)
        self.assertIsNotNone(rosreestr.cached(self.db, "flat:%s|50" % QUERY_ADDRESS,
                                              now=self.now))       # перезаписана свежей
        self.assertIsNone(rosreestr.cached(self.db, "flat:%s|77" % QUERY_ADDRESS, now=self.now))

    def test_key_separates_flat_building_and_cadnum(self):
        self.assertEqual(rosreestr.cache_key("Россия, " + QUERY_ADDRESS, None),
                         "addr:" + QUERY_ADDRESS)
        self.assertEqual(rosreestr.cache_key(QUERY_ADDRESS, " 50 "),
                         "flat:%s|50" % QUERY_ADDRESS)
        self.assertEqual(rosreestr.cache_key(QUERY_ADDRESS, None, "50:20:0070227:11136"),
                         "cadnum:50:20:0070227:11136")
        self.assertIsNone(rosreestr.cached(self.db, "addr:нет такого"))
        self.assertIsNone(rosreestr.cached(None, "addr:x"))


if __name__ == "__main__":
    unittest.main()
