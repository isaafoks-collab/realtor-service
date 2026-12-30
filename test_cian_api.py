# -*- coding: utf-8 -*-
"""ЦИАН через API поиска (пожар 09.12.2026): новейшие собственники по дате
публикации, момент публикации лота, дозатор запросов и детектор капчи,
порядок обхода городов в runner. Всё офлайн.

Запуск: python -m unittest test_cian_api"""
import contextlib
import copy
import datetime
import io
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import cian_regions
import db_schema
import enrich
import json_to_db
import parser_cian
import runner

HERE = os.path.dirname(os.path.abspath(__file__))
REGIONS = {"Одинцово": 175578, "Химки": 5044, "Москва": 1, "Подольск": 4935,
           "Мытищи": 175378}
REAL_FAST_ENTER = runner.fast_enter   # до подмен в стенде (test_failed_fast_enter…)


def offer(oid, **extra):
    item = {"id": oid, "bargainTerms": {"price": 5_000_000}, "isByHomeowner": True}
    item.update(extra)
    return item


def response(status=200, payload=None, text="", kind="application/json"):
    def json_out():
        if payload is None:
            raise ValueError("not json")
        return payload
    return type("Response", (), {
        "status_code": status, "text": text, "json": staticmethod(json_out),
        "headers": {"Content-Type": kind}, "content": text.encode("utf-8")})()


def fake_session():
    return type("Session", (), {"headers": {}})()


def reset_api():
    parser_cian._api["stamps"].clear()
    parser_cian._api["until"] = 0.0
    parser_cian._api["reason"] = ""
    parser_cian._api["streak"] = 0
    parser_cian.set_api_state_file(None)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.bodies = []

    def post(self, url, json=None, timeout=None):
        self.bodies.append(json)
        return self.responses.pop(0)


class NoPause(unittest.TestCase):
    """Пауза между запросами в тестах не нужна."""

    def setUp(self):
        self.enterContext(mock.patch.object(parser_cian, "pause", lambda *a, **k: None))
        reset_api()

    def tearDown(self):
        reset_api()


class TestQueryAndRegion(unittest.TestCase):
    def test_query_sorts_by_creation_date_and_filters_owners(self):
        query = parser_cian.json_query(175578, 2)["jsonQuery"]
        self.assertEqual(query["region"], {"type": "terms", "value": [175578]})
        self.assertEqual(query["page"], {"type": "term", "value": 2})
        # без сортировки выдача «по умолчанию» — всегда одна и та же страница
        self.assertEqual(query["sort"], {"type": "term", "value": "creation_date_desc"})
        self.assertNotIn("is_by_homeowner", query)
        owners = parser_cian.json_query(175578, 1, owners_only=True)["jsonQuery"]
        self.assertEqual(owners["is_by_homeowner"], {"type": "term", "value": True})

    def test_region_of_city(self):
        self.assertEqual(parser_cian.region_id_for("Одинцово", REGIONS), 175578)
        # у города нет своего региона — ЦИАНом он не собирается
        self.assertIsNone(parser_cian.region_id_for("Немчиновка", REGIONS))

    def test_regions_file_covers_target_cities(self):
        regions = cian_regions.load()
        self.assertEqual(regions["Одинцово"], 175578)
        for city in ("Химки", "Красногорск", "Мытищи", "Балашиха", "Подольск",
                     "Голицыно", "Кубинка"):
            self.assertIn(city, regions, city)
        self.assertTrue(all(isinstance(value, int) for value in regions.values()))


class TestPublished(unittest.TestCase):
    def test_creation_date_wins(self):
        # 23:14:31 по Москве = 20:14:31 UTC; addedTimestamp на 12 секунд позже
        self.assertEqual(parser_cian.published_of({
            "creationDate": "2026-12-08T23:14:31.783", "addedTimestamp": 1796760883}),
            "2026-12-08T20:14:31+00:00")

    def test_unix_stamp_when_no_creation_date(self):
        self.assertEqual(parser_cian.published_of({"addedTimestamp": 1796760883}),
                         "2026-12-08T20:14:43+00:00")

    def test_no_dates(self):
        self.assertIsNone(parser_cian.published_of({}))
        self.assertIsNone(parser_cian.published_of({"addedTimestamp": "x",
                                                    "creationDate": None}))


class TestActivatedAt(unittest.TestCase):
    """Момент поднятия лежит отдельно от даты появления: у 19 из 28
    собственников Одинцово addedTimestamp позже создания на дни и недели."""

    def test_enrich_reads_last_activation(self):
        rich = enrich.enrich("111", {"raw": {"addedTimestamp": 1796760883}})
        self.assertEqual(rich["activated_at"], "2026-12-08T20:14:43+00:00")
        self.assertIn("activated_at", enrich.ENRICH_COLUMNS)
        self.assertIsNone(enrich.enrich("y_1", {"price": 1})["activated_at"])

    def _db(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = sqlite3.connect(path)
        self.addCleanup(os.remove, path)
        self.addCleanup(conn.close)
        return conn

    def test_schema_adds_column_to_old_base(self):
        conn = self._db()
        conn.execute("CREATE TABLE listings (url TEXT PRIMARY KEY, city TEXT)")
        db_schema.ensure(conn)
        db_schema.ensure(conn)
        cols = [row[1] for row in conn.execute("PRAGMA table_info(listings)")]
        self.assertIn("activated_at", cols)

    def test_convert_stores_both_moments_and_keeps_them(self):
        conn = self._db()
        db_schema.ensure(conn)
        rec = {"city": "Одинцово", "url": "https://www.cian.ru/sale/flat/111/",
               "published": "2026-12-01T10:00:00+00:00",
               "raw": {"addedTimestamp": 1796760883, "bargainTerms": {"price": 5_000_000},
                       "creationDate": "2026-12-01T13:00:00.000"}}
        with redirect_stdout(io.StringIO()):
            json_to_db.convert(conn, {"111": rec}, set())
        row = conn.execute("SELECT published_at, activated_at FROM listings WHERE url=?",
                           (rec["url"],)).fetchone()
        self.assertEqual(tuple(row), ("2026-12-01T10:00:00+00:00", "2026-12-08T20:14:43+00:00"))
        # повторная запись без дат не затирает известные моменты
        with redirect_stdout(io.StringIO()):
            json_to_db.convert(conn, {"111": {"city": "Одинцово", "url": rec["url"],
                                              "raw": {}}}, set())
        row = conn.execute("SELECT published_at, activated_at FROM listings WHERE url=?",
                           (rec["url"],)).fetchone()
        self.assertEqual(tuple(row), ("2026-12-01T10:00:00+00:00", "2026-12-08T20:14:43+00:00"))


class TestCollectCityApi(NoPause):
    def setUp(self):
        super().setUp()
        self.listings, self.owners, self.seen, self.labels, self.calls = {}, {}, set(), [], []

    def run_collect(self, results, pages=1, with_all=False):
        def fake_fetch(sess, body, label):
            self.calls.append((body["jsonQuery"], label))
            return results.pop(0)
        return parser_cian.collect_city_api(
            None, "Одинцово", 175578, self.listings, self.owners, self.seen,
            log=self.labels.append, fetch=fake_fetch, pages=pages, with_all=with_all)

    def test_new_owner_is_stored_with_publish_moment(self):
        result = self.run_collect([[
            offer("111", addedTimestamp=1796760883, bargainTerms={"price": 9_000_000}),
            {"id": ""}]])
        self.assertEqual(result, (2, 1))   # найдено 2 (пустой id не в счёт новых)
        self.assertEqual(list(self.owners), ["111"])
        lot = self.listings["111"]
        self.assertEqual((lot["city"], lot["published"]),
                         ("Одинцово", "2026-12-08T20:14:43+00:00"))
        self.assertTrue(lot["last_seen"])
        self.assertIn("[OK] Одинцово (api): найдено=2, новых=1", self.labels)

    def test_publish_moment_is_not_rewritten(self):
        self.run_collect([[offer("111", addedTimestamp=1796760883)]])
        result = self.run_collect(
            [[offer("111", addedTimestamp=1796900000, note="later")]])
        self.assertEqual(result, (1, 0))
        # повторная публикация не сдвигает дату появления лота, сырые данные пополняются
        self.assertEqual(self.listings["111"]["published"], "2026-12-08T20:14:43+00:00")
        self.assertEqual(self.listings["111"]["raw"]["note"], "later")

    def test_passes_and_owner_marks(self):
        result = self.run_collect([[offer("1")], [offer("2")], [offer("3")]],
                                  pages=2, with_all=True)
        self.assertEqual(result, (3, 3))
        # сначала две страницы собственников, затем одна всех
        self.assertEqual([(q["page"]["value"], "is_by_homeowner" in q) for q, _ in self.calls],
                         [(1, True), (2, True), (1, False)])
        self.assertEqual(sorted(self.owners), ["1", "2"])
        self.assertIn("3", self.listings)

    def test_unavailable_api_stops_the_city(self):
        self.assertIsNone(self.run_collect([None]))
        self.assertEqual((self.listings, self.owners, self.labels), ({}, {}, []))
        self.assertEqual(len(self.calls), 1)


class TestDoser(NoPause):
    def setUp(self):
        super().setUp()
        self.now = 1_000_000.0

    def test_gap_between_requests(self):
        parser_cian.api_note(self.now)
        self.assertAlmostEqual(parser_cian.api_wait(self.now + 1), 3.0)
        self.assertEqual(parser_cian.api_wait(self.now + 10), 0.0)

    def test_hour_budget(self):
        for index in range(parser_cian.API_BUDGET_PER_HOUR):
            parser_cian.api_note(self.now + index * 10)
        # бюджет выбран: ждать освобождения первого запроса
        self.assertAlmostEqual(parser_cian.api_wait(self.now + 100), 3500.0)
        self.assertEqual(parser_cian.api_wait(self.now + 3601), 0.0)

    def test_block_after_captcha(self):
        parser_cian.api_block(60, "капча", self.now)
        self.assertGreater(parser_cian.api_blocked(self.now + 59 * 60), 0)
        self.assertEqual(parser_cian.api_blocked(self.now + 61 * 60), 0)
        self.assertEqual(parser_cian.api_status()[1], "капча")

    def test_captcha_page_is_a_block(self):
        body = "<!doctype html><title>Captcha - база объявлений ЦИАН</title>"
        self.assertTrue(parser_cian.captcha_response(response(200, text=body, kind="text/html")))
        self.assertFalse(parser_cian.captcha_response(response(200, payload={"data": {}})))


class TestFetchApi(NoPause):
    def setUp(self):
        super().setUp()
        self.now = 1_000_000.0
        self.sleeps = []

    def fetch(self, session, **kwargs):
        return parser_cian.fetch_api(session, {"jsonQuery": {}}, "метка",
                                     now=lambda: self.now,
                                     sleep=self.sleeps.append, **kwargs)

    def test_json_answer(self):
        session = FakeSession([response(200, {"data": {"offersSerialized": [{"id": 7}]}})])
        self.assertEqual(parser_cian.offers_of({"data": {"offersSerialized": [1]}}), [1])
        self.assertEqual(self.fetch(session), [{"id": 7}])
        self.assertEqual(len(parser_cian._api["stamps"]), 1)

    def test_captcha_pauses_api_for_an_hour(self):
        # 09.12.2026: ЦИАН отвечает HTTP 200 страницей капчи вместо JSON
        captcha = ("<!doctype html><html><head><title>Captcha - база объявлений "
                   "ЦИАН</title></head></html>")
        session = FakeSession([response(200, text=captcha, kind="text/html;charset=UTF-8")])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.fetch(session))
        self.assertGreater(parser_cian.api_blocked(self.now), 59 * 60)
        self.assertEqual(parser_cian.api_status()[1], "капча")
        # пока пауза — в сеть не ходим
        self.assertIsNone(self.fetch(FakeSession([response(200, {"data": {}})])))

    def test_429_pauses_api(self):
        session = FakeSession([response(429, text="slow down")])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.fetch(session))
        self.assertEqual(parser_cian.api_status()[1], "HTTP 429")
        self.assertGreater(parser_cian.api_blocked(self.now), 0)

    def test_other_http_error_is_not_a_block(self):
        session = FakeSession([response(500, text="oops")])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.fetch(session))
        self.assertEqual(parser_cian.api_blocked(self.now), 0)

    def test_budget_spent_waits_no_longer_than_max_wait(self):
        for index in range(parser_cian.API_BUDGET_PER_HOUR):
            parser_cian.api_note(self.now + index * 10)
        session = FakeSession([response(200, {"data": {}})])
        # ждать освобождения бюджета пришлось бы 3600 секунд — не ждём в цикле
        self.assertIsNone(self.fetch(session, max_wait=30.0))
        self.assertEqual(session.bodies, [])

    # --- состояние дозатора между процессами (29.12.2026) -------------------

    CAPTCHA = ("<!doctype html><html><head><title>Captcha - база объявлений "
               "ЦИАН</title></head></html>")

    def state_file(self):
        folder = tempfile.mkdtemp(prefix="cian_api_")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        parser_cian.set_api_state_file(os.path.join(folder, "cian_api_state.json"))
        self.addCleanup(parser_cian.set_api_state_file, None)
        return parser_cian._api_state_file

    def new_process(self):
        """Память дозатора пуста, как в только что запущенном процессе цикла."""
        parser_cian._api["stamps"].clear()
        parser_cian._api["until"] = 0.0
        parser_cian._api["reason"] = ""
        parser_cian._api["streak"] = 0

    def captcha_fetch(self):
        session = FakeSession([response(200, text=self.CAPTCHA, kind="text/html;charset=UTF-8")])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.fetch(session))

    def test_captcha_pause_survives_the_cycle_process(self):
        # 29.12.2026: циклы конвейера идут дочерними процессами; пауза, жившая
        # только в памяти процесса, терялась с его выходом — следующий цикл
        # через минуту снова стучался в API и получал ту же капчу (2644 раза
        # за трое суток). Пауза и её причина — в файле, общий для всех циклов.
        self.state_file()
        self.captcha_fetch()
        self.new_process()                           # память пуста, как в новом процессе
        self.assertGreater(parser_cian.api_blocked(self.now), 59 * 60)
        self.assertEqual(parser_cian.api_status()[1], "капча")
        # пока пауза — в сеть не ходим
        session = FakeSession([response(200, {"data": {}})])
        self.assertIsNone(self.fetch(session))
        self.assertEqual(session.bodies, [])

    def test_requests_of_the_previous_cycle_count_toward_the_budget(self):
        self.state_file()
        parser_cian.api_note(self.now)
        self.new_process()
        self.assertAlmostEqual(parser_cian.api_wait(self.now + 1), 3.0)
        self.assertEqual(len(parser_cian._api["stamps"]), 1)
        self.assertAlmostEqual(parser_cian.api_wait(self.now + 10), 0.0)

    def test_each_next_captcha_lengthens_the_pause_up_to_twelve_hours(self):
        # свежий запрос на заблокированный IP лишь продлевает блокировку:
        # 1 ч → 2 → 3 → 4 → 6 → 8 → 10 → 12 часов, пока ЦИАН не ответит.
        # 29–30.12.2026: паузы в 1–3 часа капчу не сняли — нужна длинная тишина
        self.state_file()
        minutes = 0
        for streak, expected in enumerate(parser_cian.API_BLOCK_SCHEDULE, 1):
            self.now += minutes * 60 + 1
            self.captcha_fetch()
            minutes = expected
            self.new_process()
            self.assertAlmostEqual(parser_cian.api_blocked(self.now), minutes * 60)
            self.assertEqual(parser_cian._api["streak"], streak)
        self.assertEqual(parser_cian.API_BLOCK_SCHEDULE, (60, 120, 180, 240, 360, 480, 600, 720))
        self.now += minutes * 60 + 1
        self.captcha_fetch()                      # дальше потолка пауза не растёт
        self.assertAlmostEqual(parser_cian.api_blocked(self.now), 720 * 60)
        self.assertEqual([parser_cian.block_minutes(n) for n in (0, 1, 5, 8, 9, 40, None)],
                         [60, 60, 360, 720, 720, 720, 60])
        # успешный ответ снимает серию: следующая капча — снова час
        self.now += 720 * 60 + 1
        self.assertEqual(self.fetch(FakeSession([response(200, {"data": {"offersSerialized": []}})])), [])
        self.new_process()
        self.assertEqual(parser_cian._api["streak"], 0)
        self.captcha_fetch()
        self.assertAlmostEqual(parser_cian.api_blocked(self.now), 60 * 60)

    def test_broken_state_file_does_not_break_the_doser(self):
        path = self.state_file()
        pathlib.Path(path).write_text("{не json", encoding="utf-8")
        self.assertEqual(parser_cian.api_wait(self.now), 0.0)
        self.assertEqual(self.fetch(FakeSession([response(200, {"data": {}})])), [])

    def test_standalone_run_shares_the_limiter_file(self):
        """Одиночный запуск (утренний разбор без раннера, руки) — тот же файл."""
        with mock.patch.object(parser_cian, "set_api_state_file") as setter, \
                mock.patch.object(parser_cian, "session"), \
                mock.patch.object(parser_cian, "cities_to_collect", return_value=[]), \
                mock.patch.object(parser_cian, "API_CITIES", []), \
                mock.patch.object(parser_cian.os.path, "exists", return_value=False), \
                mock.patch.object(parser_cian.os, "makedirs"), \
                mock.patch.object(parser_cian.jsonstore, "dump_atomic"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            parser_cian.main()
        setter.assert_called_once_with(os.path.join("data", "cian_api_state.json"))
        self.assertIn("ИТОГ: объектов=0", out.getvalue())

    def test_small_wait_is_slept(self):
        parser_cian.api_note(self.now)
        self.now += 1
        session = FakeSession([response(200, {"data": {}})])
        self.assertEqual(self.fetch(session), [])
        self.assertEqual(len(self.sleeps), 1)


class TestRunnerOrder(unittest.TestCase):
    def test_hot_first_then_the_longest_waiting(self):
        state = {"Химки": 500.0, "Мытищи": 100.0, "Подольск": 900.0, "cian_regular_last": 0}
        self.assertEqual(runner.cian_order(["Подольск", "Химки", "Мытищи", "Одинцово"],
                                            state, {"Одинцово"}),
                         ["Одинцово", "Мытищи", "Химки", "Подольск"])

    def test_interval_of_city(self):
        day = {"kind": "day", "hot": ["Одинцово"], "moscow": ["Москва"],
               "regular": ["Химки"],
               "intervals": {"hot": 600.0, "moscow": 3600.0, "regular": 3600.0}}
        self.assertEqual(runner.city_interval("Одинцово", day), 600.0)
        self.assertEqual(runner.city_interval("Москва", day), 3600.0)
        night = {"kind": "night", "all": ["Одинцово"], "interval": 3600.0}
        self.assertEqual(runner.city_interval("Одинцово", night), 3600.0)

    def test_yandex_targets_respect_interval_block_and_hot_limit(self):
        cities = ["Одинцово", "Химки", "Подольск"]
        stamps = {"Одинцово": 3000.0, "Химки": 3000.0, "Подольск": 0.0}
        now = 6000.0   # от последнего захода прошло 3000 секунд
        # горячий город ходит каждые 10 минут, обычные — раз в час
        self.assertEqual(runner.yandex_targets(cities, stamps, now, 3600.0,
                                               {"Одинцово": 600.0}), ["Одинцово", "Подольск"])
        self.assertEqual(runner.yandex_targets(cities, stamps, now, 3600.0,
                                               {"Одинцово": 600.0}, block_until=now + 1), [])


class TestRunnerCollect(unittest.TestCase):
    """Цикл runner офлайн: ЦИАН — по одному городу, горячий первым и не чаще
    своего интервала, обычные — не чаще запроса в REGULAR_GAP секунд."""

    def setUp(self):
        self.cfg = {"hot": {"cities": ["Одинцово"]}, "yandex": {}}
        self.plan = {"kind": "night", "all": [], "interval": 600.0}
        self.state = {}
        self.api_calls, self.yandex_calls = [], []
        self.enterContext(mock.patch.object(runner, "runner_get_last", lambda root: dict(self.state)))
        self.enterContext(mock.patch.object(parser_cian, "region_id_for",
                                            lambda city, regions=None: REGIONS.get(city)))
        self.enterContext(mock.patch.object(parser_cian, "api_blocked", lambda now=None: False))
        self.enterContext(mock.patch.object(parser_cian, "api_status", lambda: (0, "", 0)))
        import httpclient
        import parser_yandex
        self.enterContext(mock.patch.object(httpclient, "session", lambda *args, **kwargs: fake_session()))
        self.enterContext(mock.patch.object(parser_yandex, "pause", lambda *args, **kwargs: None))

        def fake_api(sess, city, rid, listings, owners, seen, log=print, **kwargs):
            self.api_calls.append(city)
            listings[city] = {"city": city}
            return 1, 0
        self.enterContext(mock.patch.object(parser_cian, "collect_city_api", fake_api))

        def fake_yandex(targets, data, log=print, stats=None, attempted=None):
            self.yandex_calls.append(list(targets))
            if stats is not None:
                stats["blocked"] = 2
            # обход дошёл только до первого города (остальные — капча подряд)
            if attempted is not None:
                attempted.extend(targets[:1])
            return 0, 0, list(targets)
        self.enterContext(mock.patch.object(parser_yandex, "collect_cities", fake_yandex))

        # быстрый вход (24.12.2026): в стендной базе пусто, пишем только в
        # память — настоящая база в каталоге проекта не трогается
        self.fast = []
        self.enterContext(mock.patch.object(
            runner, "fast_enter",
            lambda root, data, fresh, log=print: (self.fast.append(sorted(fresh))
                                                  or len(fresh), 0.5)))

    def collect(self, cities, now, pace=False):
        # now — момент (как раньше) или идущие часы (для ночного ожидания)
        clock = now if callable(now) else (lambda: now)
        data = {"listings": {}, "owners": []}
        with contextlib.redirect_stdout(io.StringIO()):
            done, extra, ran = runner.collect(cities, data, ".", set(), self.cfg,
                                              self.plan, clock, pace=pace)
        # как run_cycle: собранные города отмечаются, служебные ключи сохраняются
        for city in done:
            self.state[city] = clock()
        self.state.update(copy.deepcopy(extra))
        return done, extra, ran

    NIGHT = datetime.datetime(2026, 12, 23, 2, 0, tzinfo=runner.MSK)
    MORNING = NIGHT.replace(hour=7, minute=5)

    def paced(self, cities):
        """Ночной сбор (pace): часы идут как в жизни — ожидание двигает время."""
        clock = [10000.0]
        self.sleeps = []
        self.enterContext(mock.patch.object(runner, "msk_now", lambda: self.moment))

        def sleep(seconds):
            self.sleeps.append(seconds)
            clock[0] += seconds

        self.enterContext(mock.patch.object(runner.time_mod, "sleep", sleep))
        return self.collect(cities, lambda: clock[0], pace=True)

    def test_hot_city_first_and_regular_paced(self):
        done, extra, _ = self.collect(["Подольск", "Химки", "Одинцово"], now=10000.0)
        self.assertEqual(self.api_calls, ["Одинцово", "Подольск"])
        self.assertEqual(done, ["Одинцово", "Подольск"])
        self.assertEqual(extra["cian_regular_last"], 10000.0)
        # новый обычный город — только через REGULAR_GAP секунд после прошлого
        self.api_calls.clear()
        self.collect(["Мытищи"], now=10000.0 + runner.REGULAR_GAP / 2)
        self.assertEqual(self.api_calls, [])
        self.collect(["Мытищи"], now=10000.0 + runner.REGULAR_GAP + 50)
        self.assertEqual(self.api_calls, ["Мытищи"])

    def test_city_time_is_the_moment_of_polling(self):
        # 24.12.2026: время города — момент опроса, а не конец цикла. Раньше
        # run_cycle ставил метку после конвертации, и при интервале 10 минут
        # в конфиге Одинцово опрашивался раз в 20–26 минут.
        clock = [10000.0]

        def api(sess, city, rid, listings, owners, seen, log=print, **kwargs):
            self.api_calls.append(city)
            listings[city] = {"city": city}
            clock[0] += 300.0        # опрос города «длился» 5 минут
            return 1, 0

        self.enterContext(mock.patch.object(parser_cian, "collect_city_api", api))
        done, extra, _ = self.collect(["Подольск", "Одинцово"], lambda: clock[0])
        self.assertEqual(done, ["Одинцово", "Подольск"])
        self.assertEqual(extra["cian_collected_at"],
                         {"Одинцово": 10000.0, "Подольск": 10300.0})
        self.assertEqual(extra["cian_regular_last"], 10600.0)

    def test_city_that_failed_is_not_stamped(self):
        # сбойный город в метках не отмечается — ждёт своей попытки
        def api(sess, city, rid, listings, owners, seen, log=print, **kwargs):
            return None
        self.enterContext(mock.patch.object(parser_cian, "collect_city_api", api))
        done, extra, _ = self.collect(["Одинцово"], now=10000.0)
        self.assertEqual(done, [])
        self.assertEqual(extra["cian_collected_at"], {})

    def test_hot_city_waits_for_its_interval(self):
        self.state = {"Одинцово": 9700.0, "cian_regular_last": 0.0}
        self.collect(["Одинцово"], now=10000.0)
        self.assertEqual(self.api_calls, [])   # прошло 300 с — рано (нужно 70 % от 600)

    def test_city_without_region_is_yandex_only(self):
        done, _, _ = self.collect(["Немчиновка", "Одинцово"], now=10000.0)
        self.assertEqual(self.api_calls, ["Одинцово"])   # без региона в ЦИАН не ходим
        self.assertIn("Немчиновка", done)
        self.assertEqual(self.yandex_calls, [["Немчиновка", "Одинцово"]])

    def test_yandex_stamp_goes_only_to_cities_the_walk_reached(self):
        # 24.12.2026: обход обрывается после серии капч — неопробованные города
        # остаются «на ход» без метки, их очередь придёт в следующем обходе
        done, extra, _ = self.collect(["Немчиновка", "Одинцово"], now=10000.0)
        self.assertEqual(self.yandex_calls, [["Немчиновка", "Одинцово"]])
        self.assertEqual(extra["yandex"], {"Немчиновка": 10000.0})

    def test_api_pause_stops_other_cities(self):
        def fake_api(sess, city, rid, listings, owners, seen, log=print, **kwargs):
            self.api_calls.append(city)
            return None
        with mock.patch.object(parser_cian, "collect_city_api", fake_api), \
                mock.patch.object(parser_cian, "api_blocked", lambda now=None: True), \
                mock.patch.object(parser_cian, "api_status", lambda: (600.0, "капча", 3)):
            done, _, _ = self.collect(["Одинцово", "Химки", "Подольск"], now=10000.0)
        self.assertEqual(self.api_calls, ["Одинцово"])
        self.assertEqual(done, [])

    def test_regular_gap_is_ten_minutes(self):
        # 30.12.2026: после пожара капч обычные города — не чаще 6 запросов в
        # час (было 24): режим около 240 запросов в сутки вместо ~700–890
        self.assertEqual(runner.REGULAR_GAP, 600.0)

    def test_spam_of_captcha_pauses_yandex(self):
        done, extra, ran = self.collect(["Одинцово"], now=10000.0)
        self.assertTrue(ran)
        # на всех запросах капча и ни одной страницы — общая пауза Яндекса
        self.assertGreater(extra["yandex_block_until"], 10000.0)
        self.assertEqual(extra["yandex"], {"Одинцово": 10000.0})
        self.assertEqual(extra["yandex_stats"]["blocked"], 2)
        self.assertIn("Одинцово", done)

    def test_each_next_captcha_walk_doubles_the_yandex_pause(self):
        # 29→30.12.2026: Яндекс ставил капчу 22 обходам подряд, а пауза всё
        # время была 15 минут — ~90 капч в сутки и ни одной страницы. Теперь
        # пауза растёт: 15, 30, 60, 120, 240 минут; удачный обход снимает серию.
        import parser_yandex
        minutes, now = 0, 10000.0
        for streak, expected in enumerate((15, 30, 60, 120, 240, 240), 1):
            now += minutes * 60 + 60
            _, extra, ran = self.collect(["Одинцово"], now=now)
            self.assertTrue(ran)
            self.assertEqual(extra["yandex_block_streak"], streak)
            self.assertAlmostEqual(extra["yandex_block_until"], now + expected * 60)
            minutes = expected
        self.assertEqual(runner.YANDEX_BLOCK_MAX_MINUTES, 240)

        def ok_yandex(targets, data, log=print, stats=None, attempted=None):
            if stats is not None:
                stats["pages"] = 3
            if attempted is not None:
                attempted.extend(targets)
            return 3, 1, []

        now += minutes * 60 + 60                # пауза в 4 часа истекла
        with mock.patch.object(parser_yandex, "collect_cities", ok_yandex):
            _, extra, _ = self.collect(["Одинцово"], now=now)
        self.assertEqual(extra["yandex_block_streak"], 0)
        _, extra, _ = self.collect(["Одинцово"], now=now + 600)   # снова сплошная капча
        self.assertEqual(extra["yandex_block_streak"], 1)
        self.assertAlmostEqual(extra["yandex_block_until"], now + 600 + 15 * 60)

    def test_yandex_not_due(self):
        self.state = {"yandex": {"Одинцово": 9900.0}}
        _, _, ran = self.collect(["Одинцово"], now=10000.0)
        self.assertEqual((self.yandex_calls, ran), ([], False))

    def test_night_pass_waits_out_the_gap_in_the_same_cycle(self):
        # 23.12.2026: ночью новый цикл не начинается, пока не собраны города
        # предыдущего. Обычный город, которому рано из-за REGULAR_GAP, ждёт
        # свой промежуток здесь же — конвертация одна на проход, а не на 5–6
        # городов (до 62 за ночь).
        self.moment = self.NIGHT
        done, extra, _ = self.paced(["Подольск", "Химки", "Мытищи"])
        self.assertEqual(done, ["Подольск", "Химки", "Мытищи"])
        self.assertEqual(self.sleeps, [runner.REGULAR_GAP, runner.REGULAR_GAP])
        self.assertEqual(extra["cian_regular_last"],
                         10000.0 + 2 * runner.REGULAR_GAP)

    def test_night_pass_stops_when_morning_comes(self):
        # 07:00 МСК — города переходят к дневному расписанию, ночной сбор закрыт
        self.moment = self.MORNING
        done, _, _ = self.paced(["Подольск", "Химки"])
        self.assertEqual((done, self.api_calls, self.sleeps), ([], [], []))

    def test_night_pass_skips_fresh_cities_without_waiting(self):
        # город, собранный только что (меньше 70 % ночного интервала), не ждёт
        self.moment = self.NIGHT
        self.state = {"Химки": 10000.0 - 100, "cian_regular_last": 0.0}
        done, _, _ = self.paced(["Подольск", "Химки"])
        self.assertEqual(done, ["Подольск"])
        self.assertEqual((self.api_calls, self.sleeps), (["Подольск"], []))

    def test_night_pass_never_delays_the_hot_city(self):
        self.moment = self.NIGHT
        self.state = {"cian_regular_last": 10000.0 - 10}
        done, _, _ = self.paced(["Одинцово"])
        self.assertEqual((done, self.sleeps), (["Одинцово"], []))

    def test_new_hot_lots_enter_the_db_before_the_cycle_ends(self):
        # 24.12.2026: новый лот горячего города пишется в базу сразу после
        # опроса; лоты обычного города ждут полной конвертации в конце цикла
        done, _, _ = self.collect(["Подольск", "Одинцово"], now=10000.0)
        self.assertEqual(done, ["Одинцово", "Подольск"])
        self.assertEqual(self.fast, [["Одинцово"]])

    def test_hot_city_without_new_lots_does_not_touch_the_db(self):
        self.enterContext(mock.patch.object(
            parser_cian, "collect_city_api",
            lambda sess, city, rid, listings, owners, seen, log=print, **kw: (1, 0)))
        done, _, _ = self.collect(["Одинцово", "Подольск"], now=10000.0)
        self.assertEqual(done, ["Одинцово", "Подольск"])
        self.assertEqual(self.fast, [])

    def test_failed_fast_enter_does_not_break_the_cycle(self):
        # путь к базе указывает в никуда — ошибка в журнале, цикл идёт дальше
        logs = []
        with mock.patch.object(runner, "DB_PATH", "no-such-dir/listings.db"), \
                mock.patch.object(runner, "fast_enter", REAL_FAST_ENTER), \
                mock.patch.dict(os.environ, REALTOR_FAST_ENTER="1"), \
                mock.patch.object(runner, "log", lambda msg: logs.append(msg)):
            done, _, _ = self.collect(["Одинцово"], now=10000.0)
        self.assertEqual(done, ["Одинцово"])
        self.assertTrue(any("быстрый вход" in line for line in logs), logs)


class TestRunnerLimits(unittest.TestCase):
    """Предел конвертации и проверка диска (блок «Диск и быстрые победы»)."""

    def test_convert_timeout_is_1800_seconds(self):
        # 17.12.2026: под нагрузкой деплоя конвертация не уложилась в 900 секунд
        seen = {}

        def fake_run(*args, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(args[0], 0, "", "")

        with mock.patch.object(runner.subprocess, "run", fake_run):
            self.assertTrue(runner.run_convert("."))
        self.assertEqual(seen["timeout"], 1800)

    def test_check_disk_reports_to_the_feed_and_never_raises(self):
        calls = []
        with mock.patch.object(runner.alerts, "check_disk",
                               lambda: calls.append(1)):
            runner.check_disk()
        self.assertEqual(calls, [1])

        def broken():
            raise OSError("диск не отвечает")

        out = io.StringIO()
        with mock.patch.object(runner.alerts, "check_disk", broken), \
                redirect_stdout(out):
            runner.check_disk()          # ошибка ленты цикл не роняет
        self.assertIn("[ОШИБКА] проверка диска: OSError", out.getvalue())


class TestUserAgent(unittest.TestCase):
    """UA запросов ЦИАН совпадает по версии с TLS-профилем curl_cffi.

    30.12.2026: клиент с UA «Chrome 126» при отпечатке и sec-ch-ua Chrome 152
    получал капчу с обоих IP (сервер и ноутбук), а настоящий браузер с того же
    домашнего IP проходил. Проверка настоящая: запрос уходит на локальный
    echo-сервер, читаем заголовки, которые увидел бы сайт."""

    def test_ua_major_follows_the_library_profile(self):
        from curl_cffi.requests import impersonate
        target = impersonate.resolve_latest_browser_type("chrome")
        major = re.search(r"chrome(\d+)", target).group(1)
        self.assertEqual(parser_cian.profile_chrome_major(), major)
        self.assertIn("Chrome/%s.0.0.0" % major, parser_cian.UA)

    def test_ua_major_falls_back_when_the_library_is_silent(self):
        with mock.patch.dict("sys.modules", {"curl_cffi.requests.impersonate": None}):
            self.assertEqual(parser_cian.profile_chrome_major(), "152")

    def test_sent_ua_and_client_hints_agree(self):
        import http.server
        import threading
        import httpclient
        seen = {}

        class Echo(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.update({k.lower(): v for k, v in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            sess = httpclient.session()
            sess.headers.update(parser_cian.BASE_HEADERS)
            sess.get("http://127.0.0.1:%d/" % server.server_address[1], timeout=10)
        finally:
            server.shutdown()
            server.server_close()
        major = re.search(r"Chrome/(\d+)\.", seen["user-agent"]).group(1)
        hints = re.findall(r'"([^"]+)";v="(\d+)"', seen.get("sec-ch-ua", ""))
        versions = {version for brand, version in hints
                    if "Chrome" in brand or "Chromium" in brand}
        self.assertEqual(versions, {major})


if __name__ == "__main__":
    unittest.main(verbosity=2)
