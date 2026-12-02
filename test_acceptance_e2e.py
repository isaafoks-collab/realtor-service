# -*- coding: utf-8 -*-
"""Фаза 9: приёмка — сквозной сценарий на чистой базе, без сети.

Пять объявлений разных типов проходят настоящий конвейер (json_to_db.py
подпроцессом: UPSERT + обогащение + пересчёт вердиктов), затем каждый канал
риэлтора и Mini App проверяются на одном и том же результате.

Шаги пронумерованы: unittest выполняет тесты по алфавиту, сценарий —
по порядку номеров (05 ставит метку, 06–07 проверяют жизнь после неё).

Запуск: python -m unittest test_acceptance_e2e -v
"""
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST-NOT-A-REAL-TOKEN")

import access
import bot
import daily_digest
import db_schema
import parser_yandex
import runner
import vitrina_gen
import webapp
from test_contacts_pipeline import YANDEX_OFFER

HERE = os.path.dirname(os.path.abspath(__file__))
CODE = "ACCEPT-CODE"

OWNER_CIAN = "https://www.cian.ru/sale/flat/101/"      # собственник: флаг и телефон
AGENT_CIAN = "https://www.cian.ru/sale/flat/102/"       # «собственник» по фильтру, агент по данным
ID_ONLY = "https://www.cian.ru/sale/flat/103/"          # только id, бейдж «Собственник»
OWNER_YANDEX = "https://realty.yandex.ru/offer/%s/" % YANDEX_OFFER["offerId"]
AGENCY_YANDEX = "https://realty.yandex.ru/offer/202/"


def cian(lid, **offer):
    return {"city": "Одинцово", "raw": dict({"id": lid}, **offer)}


def payload():
    agency_offer = dict(YANDEX_OFFER)
    agency_offer["offerId"] = "202"
    agency_offer["author"] = {"category": "AGENCY", "agentName": "Миэль"}
    return {"listings": {
        "101": cian(101, bargainTerms={"price": 8_500_000}, roomsCount=2,
                    totalArea=54.0, floorNumber=3, building={"floorsCount": 9},
                    description="Продаю квартиру, собственник.",
                    isByHomeowner=True, isCalltrackingEnabled=False,
                    phones=[{"countryCode": "7", "number": "9161234567"}],
                    user={"isAgent": False, "userType": "owner"}),
        "102": cian(102, bargainTerms={"price": 7_000_000}, roomsCount=1,
                    totalArea=38.0, description="Продажа квартиры.",
                    isByHomeowner=True, isCalltrackingEnabled=True,
                    phones=[{"countryCode": "7", "number": "9160000002"}],
                    user={"isAgent": True, "userType": "realtor_not_commerce"}),
        "103": {"city": "Одинцово", "raw": {"id": "103", "raw": {}}},
        "y_201": parser_yandex.extract(YANDEX_OFFER, "Одинцово"),
        "y_202": parser_yandex.extract(agency_offer, "Одинцово"),
    }, "owners": ["101", "102", "103"]}


class AcceptanceCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="acceptance_")
        os.makedirs(os.path.join(cls.tmp, "data"))
        with open(os.path.join(cls.tmp, "data", "listings.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload(), handle, ensure_ascii=False)
        cls.db = os.path.join(cls.tmp, "listings.db")
        cls.old_access = (access.DB_PATH, os.environ.get("ACCESS_LOG"))
        access.DB_PATH = os.path.join(cls.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(cls.tmp, "access_log.txt")
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        cls.convert = subprocess.run(
            [sys.executable, os.path.join(HERE, "json_to_db.py")], cwd=cls.tmp,
            env=env, capture_output=True, text=True, encoding="utf-8")
        if cls.convert.returncode != 0:
            raise AssertionError(cls.convert.stderr[-2000:])
        cls.session = sqlite3.connect(cls.db)
        cls.session.row_factory = sqlite3.Row
        # Сервер Mini App — один на класс.
        import miniapp
        webapp.Handler.db_path = cls.db
        webapp.Handler._app = miniapp.App(cls.db, free_code=CODE,
                                          bot_token=os.environ["BOT_TOKEN"])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.cookie = cls.login()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.session.close()
        access.DB_PATH, log_path = cls.old_access
        if log_path is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = log_path
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def login(cls):
        request = urllib.request.Request(
            "http://127.0.0.1:%d/api/app/session" % cls.port,
            data=json.dumps({"code": CODE}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.headers.get("Set-Cookie").split(";")[0]

    @classmethod
    def app_get(cls, path):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (cls.port, path),
            headers={"Cookie": cls.cookie})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    @classmethod
    def app_post(cls, path, body):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (cls.port, path),
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Cookie": cls.cookie},
            method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def verdict(self, url):
        row = self.session.execute(
            "SELECT verdict, verdict_rules, price FROM listings WHERE url=?",
            (url,)).fetchone()
        return (row[0], row[1], row[2]) if row else None

    # --- конвейер -----------------------------------------------------------
    def test_01_converted_rows(self):
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM listings").fetchone()[0], 5)
        self.assertIn("verdict: проверено=5", self.convert.stdout)

    def test_02_verdicts_by_lot_type(self):
        self.assertEqual(self.verdict(OWNER_CIAN)[0], 1, "собственник ЦИАН")
        self.assertEqual(self.verdict(AGENT_CIAN)[0], 2, "агент под флагом собственника")
        self.assertIn("user_is_agent", self.verdict(AGENT_CIAN)[1])
        self.assertIn("calltracking_platform", self.verdict(AGENT_CIAN)[1])
        self.assertEqual(self.verdict(OWNER_YANDEX)[0], 1, "OWNER Яндекса")
        self.assertEqual(self.verdict(AGENCY_YANDEX)[0], 2, "AGENCY Яндекса")
        self.assertEqual(self.verdict(ID_ONLY)[0], 1, "только id: бейдж собственника")
        bad = self.session.execute(
            "SELECT COUNT(*) FROM listings WHERE verdict IS NULL OR verdict NOT IN (-1,1,2)"
        ).fetchone()[0]
        self.assertEqual(bad, 0)

    def test_03_enrich_filled_by_pipeline(self):
        row = self.session.execute(
            "SELECT total_area, floor_number, floors_count, is_by_homeowner, "
            "description_short FROM listings WHERE url=?", (OWNER_CIAN,)).fetchone()
        self.assertEqual(tuple(row)[:4], (54.0, 3, 9, 1))
        self.assertIn("собственник", row[4])

    # --- каждый канал показывает одно и то же --------------------------------
    def test_04a_search_shows_two_owners_only(self):
        result = webapp.search(self.db, city="Одинцово", limit=50)
        self.assertEqual(sorted(item["url"] for item in result["items"]),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))

    def test_04b_digest_queue_bot_and_showcase_agree(self):
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(hours=24)).isoformat()
        rows, total = daily_digest.select_new(self.session, since)
        self.assertEqual(sorted(row[0] for row in rows),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))
        queued = runner.queue_new_owners(self.db, since_iso=since)
        self.assertEqual(sorted(row[0] for row in queued),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))
        bot.DB = self.db
        sql, args = bot.podbor_query({"city": "Одинцово"}, 30)
        self.assertEqual(sorted(row[0] for row in self.session.execute(sql, args)),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))
        owners, agents = vitrina_gen.pick_lots(self.session)
        self.assertEqual(sorted(row[0] for row in owners),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))
        self.assertEqual(sorted(row[0] for row in agents),
                         sorted([AGENT_CIAN, AGENCY_YANDEX]))

    # --- Mini App и «Первый звонок» -----------------------------------------
    def test_05_mini_app_lists_owners_and_agent_call_removes_lot(self):
        data = self.app_get("/api/app/lots?city=%D0%9E%D0%B4%D0%B8%D0%BD%D1%86%D0%BE%D0%B2%D0%BE&limit=50")
        self.assertEqual(sorted(item["url"] for item in data["items"]),
                         sorted([OWNER_CIAN, OWNER_YANDEX]))
        # Риэлтор позвонил по лоту ЦИАН — ответил агент (номер коллтрекинга).
        self.app_post("/api/app/call", {"url": OWNER_CIAN})
        answer = self.app_post("/api/app/call_result",
                               {"url": OWNER_CIAN, "result": "agent",
                                "note": "приёмка: агент"})
        self.assertTrue(answer["marked"]["changed"])
        self.assertEqual(answer["stats"]["agent"], 1)
        self.assertEqual(self.verdict(OWNER_CIAN)[:2], (2, "human_marked_agent"))
        result = webapp.search(self.db, city="Одинцово", limit=50)
        self.assertEqual([item["url"] for item in result["items"]], [OWNER_YANDEX])
        incident = self.session.execute(
            "SELECT incident_count, last_incident FROM source_health "
            "WHERE source='cian'").fetchone()
        self.assertEqual(incident[0], 1)
        self.assertIn("приёмка: агент", incident[1])

    def test_06_marked_lot_stays_agent_after_full_recompute(self):
        stats_path = os.path.join(self.tmp, "recompute.out")
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        outputs = []
        for _ in range(2):
            proc = subprocess.run(
                [sys.executable, os.path.join(HERE, "owner_classifier.py"),
                 "--db", self.db, "--json", os.path.join(self.tmp, "data", "listings.json"),
                 "--apply"], cwd=self.tmp, env=env, capture_output=True,
                text=True, encoding="utf-8", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            outputs.append(proc.stdout)
        self.assertIn("обновлено=0", outputs[0], outputs[0])
        self.assertEqual(self.verdict(OWNER_CIAN)[:2], (2, "human_marked_agent"))
        self.assertEqual(self.verdict(AGENT_CIAN)[0], 2)
        self.assertEqual(self.verdict(OWNER_YANDEX)[0], 1)
        self.assertNotIn("переходы вердикта", outputs[0])

    def test_07_stale_check_reports_nothing(self):
        env = dict(os.environ, PYTHONPATH=HERE, PYTHONUTF8="1")
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "scripts", "audit_owners.py"),
             "--stale-check", "--db", self.db,
             "--json", os.path.join(self.tmp, "data", "listings.json")],
            cwd=HERE, env=env, capture_output=True, text=True, encoding="utf-8",
            timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("даёт не 1: 0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
