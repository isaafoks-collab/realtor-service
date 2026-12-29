# -*- coding: utf-8 -*-
"""Журнал прогонов парсера на сайте (runlog.py, /status) — 16.12.2026.

Офлайн: временные каталоги, подменённые пути (REALTOR_RUNLOG*), свой сервер
на 127.0.0.1. Запуск: python -m unittest test_runlog -v
"""
import contextlib
import datetime
import http.client
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import access
import alerts
import daily_digest
import db_schema
import httpclient
import localclient
import miniapp
import parser_cian
import parser_yandex
import runlog
import runner
import webapp

CODE = "TEST-CODE-FOR-STATUS"
REGIONS = {"Одинцово": 175578, "Химки": 4743}
URL = "https://cian.ru/sale/flat/123456789/"
ENV_NAMES = ("REALTOR_RUNLOG", "REALTOR_RUNLOG_LIVE")


def write_text(path, text):
    pathlib.Path(path).write_text(text, encoding="utf-8")


def read_text(path):
    return pathlib.Path(path).read_text(encoding="utf-8")


def save_env(names):
    return {name: os.environ.get(name) for name in names}


def restore_env(saved):
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def point_journal(folder):
    """Журнал и пульс — в data/ этого каталога."""
    os.environ["REALTOR_RUNLOG"] = os.path.join(folder, "run_log.json")
    os.environ["REALTOR_RUNLOG_LIVE"] = os.path.join(folder, "runner_live.json")


def run_status(record):
    return runlog.run_status(record)


class EnvCase(unittest.TestCase):
    """Журнал, пульс и лента тревог — во временном каталоге."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runlog_")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        self.env = save_env(ENV_NAMES)
        point_journal(self.data)
        self.saved_alerts = alerts.PATH
        alerts.PATH = os.path.join(self.data, "alerts.json")

    def tearDown(self):
        restore_env(self.env)
        alerts.PATH = self.saved_alerts
        shutil.rmtree(self.tmp, ignore_errors=True)

    def blocked_folder(self):
        """Путь, внутри которого каталог не создать (это файл)."""
        blocked = os.path.join(self.tmp, "not-a-dir")
        write_text(blocked, "файл")
        return blocked


class JournalCase(EnvCase):
    def test_missing_or_broken_file_is_empty(self):
        journal = pathlib.Path(self.data, "run_log.json")
        self.assertEqual(runlog.load(), [])
        write_text(journal, "{не json")
        self.assertEqual(runlog.load(), [])
        write_text(journal, "[1, \"мимо\", {\"kind\": \"start\"}]")
        self.assertEqual(runlog.load(), [{"kind": "start"}])

    def test_add_keeps_order_and_sets_time(self):
        first = runlog.add({"kind": "start", "text": "конвейер запущен"})
        second = runlog.add({"kind": "morning", "ok": True, "dur_s": 5,
                             "at": "2026-12-16T04:00:00+00:00"})
        self.assertEqual([item["kind"] for item in runlog.load()],
                         ["start", "morning"])
        self.assertEqual(second["at"], "2026-12-16T04:00:00+00:00")
        datetime.datetime.fromisoformat(first["at"])   # время записи — ISO
        # рядом файл блокировки писателей
        self.assertTrue(pathlib.Path(self.data, "run_log.json.lock").exists())

    def test_old_records_dropped_beyond_limit(self):
        with mock.patch.object(runlog, "LIMIT", 5):
            for number in range(8):
                runlog.add({"kind": "morning", "text": "прогон %d" % number})
        records = runlog.load()
        self.assertEqual([item["text"] for item in records],
                         ["прогон %d" % number for number in range(3, 8)])

    def test_texts_are_redacted_and_bounded(self):
        record = runlog.add({
            "kind": "cycle",
            "error": "https://x-access-token:secret-value@github.com/x.git "
                     + "длинно" * 200,
            "text": "x" * 1000,
            "notes": [{"level": "error", "n": 1, "text": "y" * 500},
                      {"level": "error", "n": 2, "text": "https://u:p@h/"},
                      "мимо"]})
        self.assertNotIn("secret-value", record["error"])
        self.assertIn("<скрыт>", record["error"])
        self.assertLessEqual(len(record["error"]), 400)
        self.assertLessEqual(len(record["text"]), 400)
        self.assertEqual(len(record["notes"][0]["text"]), 240)   # обрезано
        self.assertNotIn("u:p@", record["notes"][1]["text"])
        self.assertEqual(record["notes"][1]["n"], 2)


class CycleCase(EnvCase):
    def cycle(self, mode="day", planned=("Одинцово",), before=100, now=None):
        self.now = time.time() if now is None else now
        self.journal = runlog.Cycle(mode, planned, before, now=self.now)
        return self.journal

    def test_ordinary_lines_are_not_notes(self):
        journal = self.cycle()
        for line in ("[ДЕНЬ] на ход: Одинцово",
                     "[OK] Одинцово (api): найдено=40, новых=3",
                     "[ОЧЕРЕДЬ] новых собственников: 2 (день — к отправке)"):
            journal.note(line)
        self.assertEqual(journal.record.get("notes", []), [])

    def test_same_notes_collapse_with_counter(self):
        journal = self.cycle()
        journal.note("[ПРОПУСК] Химки (стр. 2): HTTP 403")
        journal.note("[ПРОПУСК] Подольск (стр. 3): HTTP 403")
        journal.note("[БЛОК] Одинцово (стр. 1): Яндекс отдал капчу вместо каталога")
        journal.note("[ОЧИСТКА] Химки: пропущено чужих объявлений — 12 (адрес — Москва)")
        journal.note("[ОЧИСТКА] Подольск: пропущено чужих объявлений — 3 (адрес — Москва)")
        journal.note("[ЦИАН] API на паузе (лимит): 3 городов ждут до 16.12 19:30")
        notes = [self.journal._notes[key] for key in self.journal._order]
        self.assertEqual(notes, [
            {"level": "warn", "n": 2, "text": "[ПРОПУСК] HTTP 403"},
            {"level": "warn", "n": 1,
             "text": "[БЛОК] Яндекс отдал капчу вместо каталога"},
            {"level": "info", "n": 2,
             "text": "[ОЧИСТКА] пропущено чужих объявлений — 12 (адрес — Москва)"},
            {"level": "warn", "n": 1,
             "text": "[ЦИАН] 3 городов ждут до 16.12 19:30"}])

    def test_notes_are_capped(self):
        # причины разные — каждая занимает место; одинаковые сворачиваются
        journal = self.cycle()
        letters = "abcdefghijklm"
        for letter in letters[:runlog.NOTE_LIMIT + 3]:
            journal.note("[ОШИБКА] Одинцово: причина %s" % letter)
        self.assertEqual(len(journal._order), runlog.NOTE_LIMIT)
        self.assertEqual(journal.record["notes_more"], 3)

    def test_close_ok(self):
        journal = self.cycle(before=100)
        journal.report.update(cian_waiting=1,
                              yandex={"cities": 1, "pages": 4, "blocked": 1})
        journal.record.update(after=103, collected=["Одинцово"], convert="ok",
                              queued=2)
        status = journal.close(now=self.now + 312)
        self.assertEqual(status, "ok")
        record = runlog.load()[-1]
        self.assertEqual((record["dur_s"], record["new"]), (312, 3))
        self.assertEqual((record["queued"], record["cian_waiting"]), (2, 1))
        self.assertEqual(record["yandex"],
                         {"cities": 1, "pages": 4, "blocked": 1})
        self.assertTrue(record["ok"])
        self.assertEqual(alerts.load(), [])      # норма — без тревог

    def test_close_warn_fail_and_skip(self):
        journal = self.cycle()
        journal.note("[ПРОПУСК] Химки (стр. 2): HTTP 403")
        journal.record.update(after=100, collected=["Одинцово"])
        self.assertEqual(journal.close(now=self.now + 5), "warn")
        journal = self.cycle()
        journal.record.update(after=101, collected=["Одинцово"], convert="fail")
        self.assertEqual(journal.close(now=self.now + 5), "fail")
        journal = self.cycle(mode="night", planned=("Одинцово", "Химки"))
        self.assertEqual(journal.close(now=self.now + 2), "skip")
        statuses = [run_status(item) for item in runlog.load()]
        self.assertEqual(statuses, ["warn", "fail", "skip"])
        # записи неполные — тоже «пусто», а не норма
        self.assertEqual(runlog.run_status({"kind": "cycle"}), "skip")

    def test_close_survives_unwritable_journal(self):
        journal = self.cycle()
        journal.path = os.path.join(self.blocked_folder(), "run_log.json")
        self.assertIsNone(journal.close(now=self.now + 1))
        self.assertTrue(journal.error)

    def test_failed_run_goes_to_alert_feed(self):
        journal = self.cycle()
        journal.fail("RuntimeError: сеть упала")
        self.assertEqual(journal.close(now=self.now + 1), "fail")
        record = runlog.load()[-1]
        self.assertEqual(record["error"], "RuntimeError: сеть упала")
        feed = alerts.latest()
        self.assertEqual(len(feed), 1)
        self.assertEqual(feed[0]["source"], "runner")
        self.assertIn("сеть упала", feed[0]["text"])
        # сбой конвертера без исключения — причина из замечаний
        journal = self.cycle()
        journal.note("[ОШИБКА] json_to_db: код 1: база занята")
        journal.record.update(after=100, collected=["Одинцово"], convert="fail")
        journal.close(now=self.now + 1)
        self.assertIn("база занята", alerts.latest()[0]["text"])


class BeatCase(EnvCase):
    def test_beat_writes_and_throttles(self):
        live = pathlib.Path(self.data, "runner_live.json")
        start = time.time() - 1000
        state = runlog.beat(now=start)
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(state["started_at"], state["at"])
        self.assertIsNone(state["cycle"])
        # то же состояние раньше MIN_BEAT_SEC — файла не касаемся
        written = live.stat().st_mtime_ns
        self.assertEqual(runlog.beat(now=start + 30), state)
        self.assertEqual(live.stat().st_mtime_ns, written)
        later = runlog.beat(now=start + runlog.MIN_BEAT_SEC + 1)
        self.assertNotEqual(later["at"], state["at"])
        self.assertEqual(later["started_at"], state["started_at"])
        # начался прогон — пишем сразу, время старта процесса не меняется
        busy = runlog.beat(cycle=later["at"], cities=["Одинцово"],
                           now=start + runlog.MIN_BEAT_SEC + 2)
        self.assertEqual((busy["cycle"], busy["cities"], busy["started_at"]),
                         (later["at"], ["Одинцово"], state["started_at"]))

    def test_new_pid_resets_started_at(self):
        first = runlog.beat(now=time.time())
        with mock.patch.object(runlog.os, "getpid", return_value=first["pid"] + 1):
            second = runlog.beat(now=time.time())
        self.assertEqual(second["pid"], first["pid"] + 1)
        self.assertEqual(second["started_at"], second["at"])


class RunnerStateCase(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 16, 16, 0, tzinfo=runlog.MSK)   # 16:00 МСК

    def state(self, live, last_end=None, alive=True, now=None):
        now = self.NOW if now is None else now
        with mock.patch.object(runlog, "pid_alive", return_value=alive):
            return runlog.runner_state(live, last_end, now)

    def test_unknown_and_down(self):
        self.assertEqual(self.state(None)[0], "unknown")
        self.assertEqual(self.state({"pid": 1}, alive=False),
                         ("down", "процесс конвейера не найден — systemd "
                          "перезапустит его сам"))

    def test_busy_and_stuck(self):
        live = {"pid": 1, "cycle": "2026-12-16T12:50:00+00:00",
                "cities": ["Одинцово", "Химки"], "at": "2026-12-16T12:50:00+00:00"}
        self.assertEqual(self.state(live),
                         ("busy", "идёт прогон с 16.12 15:50 МСК, городов: 2"))
        live["cycle"] = "2026-12-16T13:30:00+00:00"
        late = (datetime.datetime.fromisoformat(live["cycle"])
                + datetime.timedelta(minutes=runlog.STUCK_MIN + 1))
        self.assertEqual(self.state(live, now=late)[0], "stuck")

    def test_night_pass_is_not_stuck_before_four_hours(self):
        # ночной прогон идёт без разрыва (23.12.2026): обычные города ждут свой
        # промежуток в одном проходе — два часа это норма, а не «завис»
        started = datetime.datetime(2026, 12, 16, 20, 30,
                                    tzinfo=datetime.timezone.utc)  # 23:30 МСК
        live = {"pid": 1, "cycle": started.isoformat(), "cities": ["Одинцово"]}
        soon = started + datetime.timedelta(minutes=runlog.STUCK_MIN + 1)
        self.assertEqual(self.state(live, now=soon)[0], "busy")
        late = started + datetime.timedelta(minutes=runlog.STUCK_MIN_NIGHT + 1)
        self.assertEqual(self.state(live, now=late)[0], "stuck")

    def test_silent_depends_on_day_or_night(self):
        live = {"pid": 1, "at": "2026-12-16T12:45:00+00:00", "cycle": None}
        self.assertEqual(self.state(live)[0], "ok")             # 15 мин — день
        self.assertEqual(
            self.state(live, now=self.NOW + datetime.timedelta(minutes=20))[0],
            "silent")
        night = self.NOW.replace(hour=23, minute=10)             # 20:10 UTC
        self.assertEqual(self.state(live, now=night)[0], "silent")
        # ночью пульс старый (3 ч 10 мин), а журнал говорит: прогон только что
        quiet = {"pid": 1, "at": "2026-12-16T17:00:00+00:00", "cycle": None}
        self.assertEqual(self.state(quiet, now=night)[0], "silent")
        self.assertEqual(
            self.state(quiet, "2026-12-16T19:35:00+00:00", now=night)[0], "ok")

    def test_without_pulse_file_runs_still_count(self):
        # пульса нет (старая сборка), прогоны в журнале есть
        self.assertEqual(self.state({}, "2026-12-16T12:58:00+00:00")[0], "ok")
        self.assertEqual(self.state({}, "2026-12-16T10:00:00+00:00")[0], "silent")


class ViewCase(EnvCase):
    def test_totals_last_day_and_order(self):
        now = datetime.datetime(2026, 12, 16, 16, 0,
                                tzinfo=datetime.timezone.utc)
        stamp = now.timestamp()
        runlog.add({"kind": "start", "text": "конвейер запущен",
                    "at": runlog._stamp(stamp - 3 * 3600)})
        old = runlog.Cycle("night", ("Одинцово",), 1, now=stamp - 30 * 3600)
        old.record.update(after=50, collected=["Одинцово"], convert="ok",
                          queued=7)
        old.close(now=stamp - 30 * 3600 + 60)
        first = runlog.Cycle("day", ("Одинцово", "Химки"), 100, now=stamp - 600)
        first.record.update(after=103, collected=["Одинцово"], convert="ok",
                            queued=2)
        first.close(now=stamp - 300)
        second = runlog.Cycle("day", ("Одинцово",), 103, now=stamp - 200)
        second.record.update(after=103, collected=["Одинцово"], convert="fail")
        second.close(now=stamp - 100)
        alerts.add("[СБОЙ] тест", source="runner", now=stamp)
        picture = runlog.view(self.data, now=stamp)
        self.assertEqual(picture["totals"],
                         {"runs": 2, "failed": 1, "new": 3, "queued": 2})
        self.assertEqual([row["kind"] for row in picture["runs"]],
                         ["cycle", "cycle", "start", "cycle"])
        self.assertEqual([row["status"] for row in picture["runs"]],
                         ["fail", "ok", "start", "ok"])
        self.assertEqual(picture["last_run"]["dur_s"], 100)
        # пульса нет (старая сборка) — состояние видно по журналу: прогон
        # закончился 100 секунд назад, конвейер работает
        self.assertEqual(picture["runner"]["state"], "ok")
        self.assertGreaterEqual(picture["alert_counts"]["error"], 1)
        self.assertEqual(picture["alerts"][0]["text"], "[СБОЙ] тест")
        # срез и испорченный предел; последний прогон ищется среди всех записей
        narrow = runlog.view(self.data, limit=1, now=stamp)
        self.assertEqual(len(narrow["runs"]), 1)
        self.assertEqual(narrow["last_run"]["dur_s"], 100)
        self.assertEqual(
            len(runlog.view(self.data, limit="мимо", now=stamp)["runs"]), 1)


class RunnerJournalCase(EnvCase):
    """run_cycle с подменённым сбором: каждый настоящий прогон — в журнале."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp
        self.saved = {name: getattr(runner, name) for name in (
            "collect", "run_convert", "queue_new_owners", "runner_get_last",
            "runner_set_last", "cycle_plan")}

    def tearDown(self):
        runner._NOTE_SINK = None
        for name, value in self.saved.items():
            setattr(runner, name, value)
        super().tearDown()

    def plan(self, cities=("Одинцово",), kind="day"):
        runner.cycle_plan = lambda cfg, now, last: {
            "kind": kind, "hot": list(cities), "regular": [], "moscow": [],
            "intervals": {}}
        runner.runner_get_last = lambda root: {}
        runner.runner_set_last = lambda root, state: None
        runner.run_convert = lambda root: True
        runner.queue_new_owners = lambda *args, **kwargs: ["a", "b"]

    def test_cycle_is_recorded(self):
        self.plan(("Одинцово", "Химки"))
        write_text(pathlib.Path(self.data, "listings.json"), json.dumps(
            {"listings": {"y_1": {"url": "https://realty.yandex.ru/offer/1/"}},
             "owners": []}))
        calls = []

        def fake_collect(cities, data, root, seen, cfg=None, plan=None):
            calls.append(sorted(data["listings"]))
            data["listings"]["y_9"] = {"url": "https://realty.yandex.ru/offer/9/"}
            runner.log("[ПРОПУСК] Химки (стр. 2): HTTP 403")
            runner.log("[OK] Одинцово (api): найдено=40, новых=1")
            return ["Одинцово"], {}, True

        runner.collect = fake_collect
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_cycle({}, self.root))
        self.assertEqual(calls, [["y_1"]])       # буфер читается с диска
        record = runlog.load()[-1]
        self.assertEqual(record["kind"], "cycle")
        self.assertEqual((record["mode"], record["planned"]),
                         ("day", ["Одинцово", "Химки"]))
        self.assertEqual((record["before"], record["after"], record["new"]),
                         (1, 2, 1))
        self.assertEqual(
            (record["collected"], record["convert"], record["queued"]),
            (["Одинцово"], "ok", 2))
        self.assertEqual([note["text"] for note in record["notes"]],
                         ["[ПРОПУСК] HTTP 403"])
        self.assertGreaterEqual(record["dur_s"], 0)
        # пульс: прогон закончен, процесс — этот
        live = json.loads(read_text(pathlib.Path(self.data, "runner_live.json")))
        self.assertEqual((live["pid"], live["cycle"]), (os.getpid(), None))
        self.assertIsNone(runner._NOTE_SINK)
        # вне прогона log() в журнал сайта не пишет
        runner.log("[ОШИБКА] вне прогона")
        self.assertEqual(runlog.load()[-1]["notes"][0]["n"], 1)

    def test_city_time_is_the_poll_moment_not_the_cycle_end(self):
        # 24.12.2026: метка города — момент опроса. Когда её ставили в конце
        # цикла, после конвертации, Одинцово ждал свои 10 минут уже после неё
        # и опрашивался раз в 20–26 минут. Города без времени опроса (собирает
        # только Яндекс) отмечаются как раньше — концом цикла.
        self.plan(("Одинцово", "Немчиновка"))
        saved = []
        runner.runner_set_last = lambda root, state: saved.append(state)
        stamps = iter([1000.0, 1540.0])     # опрос; конец конвертации (+9 минут)

        class Moment:
            def __init__(self, ts):
                self.ts = ts

            def timestamp(self):
                return self.ts

            def isoformat(self):
                return datetime.datetime.fromtimestamp(
                    self.ts, datetime.timezone.utc).isoformat()

        fake = mock.Mock()

        def fake_now(tz=None):
            # log() печатает московское время — ему настоящие часы
            if tz is datetime.timezone.utc:
                return Moment(next(stamps))
            return datetime.datetime.now(tz)

        fake.now.side_effect = fake_now
        runner.collect = lambda cities, data, root, seen, cfg=None, plan=None: (
            ["Одинцово", "Немчиновка"],
            {"cian_collected_at": {"Одинцово": 1000.0}}, True)
        with mock.patch.object(runner, "datetime", fake), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_cycle({}, self.root))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["Одинцово"], 1000.0)
        self.assertEqual(saved[0]["Немчиновка"], 1540.0)
        self.assertNotIn("cian_collected_at", saved[0])

    def test_idle_tick_does_not_read_the_buffer(self):
        # 24.12.2026: буфер 141 МБ читался в начале каждого такта, даже когда
        # ни один город не был «на ход», — на 1 ГБ это гнало машину в своп
        self.plan(())
        with mock.patch.object(runner.jsonstore, "load_store") as loader:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(runner.run_cycle({}, self.root))
        loader.assert_not_called()

    def test_crashed_cycle_is_recorded_and_reraised(self):
        self.plan()

        def broken(cities, data, root, seen, cfg=None, plan=None):
            raise RuntimeError("сеть упала")

        runner.collect = broken
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                runner.run_cycle({}, self.root)
        record = runlog.load()[-1]
        self.assertEqual(run_status(record), "fail")
        self.assertIn("RuntimeError: сеть упала", record["error"])
        self.assertFalse(record["ok"])
        self.assertEqual(alerts.latest()[0]["source"], "runner")
        self.assertIsNone(runner._NOTE_SINK)

    def test_nothing_to_do_leaves_no_record(self):
        self.plan(())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(runner.run_cycle({}, self.root))
        self.assertEqual(runlog.load(), [])
        self.assertFalse(pathlib.Path(self.data, "runner_live.json").exists())

    def test_night_cycle_is_one_pass(self):
        # 23.12.2026: ночной прогон идёт без разрыва — новый цикл не начинается,
        # пока не собраны города предыдущего (pace); дневному ожидание не нужно
        plans = iter([
            {"kind": "night", "all": ["Одинцово", "Химки"], "interval": 3600.0},
            {"kind": "day", "hot": ["Одинцово"], "regular": [],
             "moscow": [], "intervals": {}}])
        runner.cycle_plan = lambda cfg, now, last: next(plans)
        runner.runner_get_last = lambda root: {}
        runner.runner_set_last = lambda root, state: None
        runner.run_convert = lambda root: True
        runner.queue_new_owners = lambda *args, **kwargs: []
        paces = []

        def fake_collect(cities, data, root, seen, cfg=None, plan=None,
                         pace=False):
            paces.append(pace)
            return ["Одинцово"], {}, True

        runner.collect = fake_collect
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_cycle({}, self.root))
            self.assertTrue(runner.run_cycle({}, self.root))
        self.assertEqual(paces, [True, False])
        self.assertEqual([row["mode"] for row in runlog.load()],
                         ["night", "day"])
        self.assertEqual([row["planned"] for row in runlog.load()],
                         [["Одинцово", "Химки"], ["Одинцово"]])

    def test_journal_failure_does_not_break_cycle(self):
        self.plan()
        runner.collect = lambda cities, data, root, seen, cfg=None, plan=None: (
            list(cities), {}, True)
        os.environ["REALTOR_RUNLOG"] = os.path.join(self.blocked_folder(),
                                                    "run_log.json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(runner.run_cycle({}, self.root))
        self.assertIn("[ОШИБКА] журнал прогонов на сайте не записался",
                      out.getvalue())
        self.assertIsNone(runner._NOTE_SINK)

    def test_started_adds_start_record(self):
        with contextlib.redirect_stdout(io.StringIO()):
            runner.started(self.root)
        self.assertEqual(runlog.load()[-1]["kind"], "start")
        # журнал недоступен — только строка в журнале сервера, без исключения
        os.environ["REALTOR_RUNLOG"] = os.path.join(self.blocked_folder(),
                                                    "run_log.json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            runner.started(self.root)
        self.assertIn("[ОШИБКА] журнал прогонов на сайте не записался",
                      out.getvalue())


class SupervisorCase(EnvCase):
    """Раннер-супервизор (24.12.2026): цикл — дочерний процесс; буфер и пульс
    только когда есть работа; в пульсе — pid родителя, а не процесса цикла."""

    MOMENT = datetime.datetime(2026, 12, 24, 15, 0, tzinfo=runner.MSK)

    def setUp(self):
        super().setUp()
        self.cfg = {"hot": {"cities": ["Одинцово"], "interval_minutes": 10},
                    "regular": {"cities": [], "interval_minutes": 60},
                    "moscow": {"cities": [], "interval_minutes": 60},
                    "night": {"every_minutes": 60}}
        self.state_path = os.path.join(self.tmp, "runner_state.json")
        self.saved_state = os.environ.get("REALTOR_RUNNER_STATE")
        os.environ["REALTOR_RUNNER_STATE"] = self.state_path
        self.saved = (runner._PARENT_PID, dict(runner._STATE_CACHE))
        self.enterContext(mock.patch.object(runner, "msk_now", lambda: self.MOMENT))

    def tearDown(self):
        os.environ.pop("REALTOR_RUNNER_PARENT", None)
        runner._PARENT_PID, cache = self.saved
        runner._STATE_CACHE.clear()
        runner._STATE_CACHE.update(cache)
        if self.saved_state is None:
            os.environ.pop("REALTOR_RUNNER_STATE", None)
        else:
            os.environ["REALTOR_RUNNER_STATE"] = self.saved_state
        super().tearDown()

    def write_state(self, **stamps):
        write_text(pathlib.Path(self.state_path), json.dumps(stamps))

    def test_tick_without_due_cities_spawns_nothing(self):
        self.write_state(Одинцово=self.MOMENT.timestamp() - 100)        # опрошен 100 с назад
        with mock.patch.object(runner.subprocess, "run") as spawn:
            self.assertEqual(runner.run_tick(self.cfg, self.tmp), 0)
        spawn.assert_not_called()

    def test_tick_with_due_city_spawns_one_cycle_process(self):
        self.write_state(Одинцово=self.MOMENT.timestamp() - 1200)
        with mock.patch.object(runner.subprocess, "run",
                               return_value=mock.Mock(returncode=0)) as spawn:
            self.assertEqual(runner.run_tick(self.cfg, self.tmp), 0)
        self.assertEqual(spawn.call_count, 1)
        args, kwargs = spawn.call_args
        self.assertEqual(args[0], [sys.executable, os.path.abspath(runner.__file__),
                                   "цикл"])
        self.assertEqual(kwargs["cwd"], self.tmp)
        self.assertEqual(kwargs["env"]["REALTOR_RUNNER_PARENT"], str(os.getpid()))

    def test_failed_cycle_comes_back_as_nonzero_code(self):
        self.write_state(Одинцово=self.MOMENT.timestamp() - 1200)
        with mock.patch.object(runner.subprocess, "run",
                               return_value=mock.Mock(returncode=1)) as spawn:
            self.assertEqual(runner.run_tick(self.cfg, self.tmp), 1)
        spawn.assert_called_once()

    def test_parent_reads_fresh_state_not_its_cache(self):
        # кэш родителя никто не обновляет (состояние пишет процесс цикла)
        runner._STATE_CACHE[self.state_path] = {"Одинцово": 0}
        self.write_state(Одинцово=self.MOMENT.timestamp() - 100)
        self.assertFalse(runner.due_now(self.cfg, self.tmp))
        self.write_state(Одинцово=self.MOMENT.timestamp() - 1200)
        self.assertTrue(runner.due_now(self.cfg, self.tmp))

    def test_cycle_process_puts_parent_pid_into_the_heartbeat(self):
        runner._PARENT_PID = os.getppid()
        self.enterContext(mock.patch.object(
            runner, "cycle_plan",
            lambda cfg, now, last: {"kind": "day", "hot": ["Одинцово"],
                                    "regular": [], "moscow": [], "intervals": {}}))
        self.enterContext(mock.patch.object(
            runner, "collect",
            lambda cities, data, root, seen, cfg=None, plan=None: (
                ["Одинцово"], {}, True)))
        self.enterContext(mock.patch.object(runner, "run_convert", lambda root: True))
        self.enterContext(mock.patch.object(
            runner, "queue_new_owners", lambda *args, **kwargs: []))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_cycle({}, self.tmp))
        live = json.loads(read_text(pathlib.Path(self.data, "runner_live.json")))
        self.assertEqual(live["pid"], os.getppid())
        self.assertNotEqual(live["pid"], os.getpid())
        self.assertIsNot(False, runlog.pid_alive(live["pid"]))

    def test_child_body_runs_one_cycle_and_exits_zero(self):
        # пустой план: ничего не собирает и не читает; pid родителя не разобрался
        # — в пульсе будет свой (как у тестов и ручного запуска)
        self.enterContext(mock.patch.object(
            runner, "cycle_plan",
            lambda cfg, now, last: {"kind": "day", "hot": [], "regular": [],
                                    "moscow": [], "intervals": {}}))
        os.environ["REALTOR_RUNNER_PARENT"] = "не число"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run_in_child(), 0)
        self.assertIsNone(runner._PARENT_PID)

    def test_child_body_turns_a_crash_into_exit_code(self):
        def broken(*args, **kwargs):
            raise RuntimeError("сеть упала")

        self.enterContext(mock.patch.object(runner, "run_cycle", broken))
        os.environ["REALTOR_RUNNER_PARENT"] = str(os.getppid())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runner.run_in_child(), 1)
        self.assertEqual(runner._PARENT_PID, os.getppid())
        self.assertIn("[ОШИБКА] цикл: RuntimeError: сеть упала", out.getvalue())

    def test_child_body_shares_the_cian_limiter_through_a_file(self):
        # 29.12.2026: пауза ЦИАН после капчи жила в памяти процесса цикла и
        # терялась с его выходом — теперь состояние дозатора лежит в файле
        import parser_cian
        self.enterContext(mock.patch.object(runner, "ROOT", self.tmp))
        self.enterContext(mock.patch.object(runner, "run_cycle", lambda cfg, root: None))
        self.addCleanup(parser_cian.set_api_state_file, None)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run_in_child(), 0)
        self.assertEqual(parser_cian._api_state_file,
                         os.path.join(self.tmp, "data", "cian_api_state.json"))

    def test_cycle_command_runs_in_a_real_child_process(self):
        # настоящий запуск «python runner.py цикл» с пустым конфигом: ничего
        # не собирает, не читает буфер, выходит с кодом 0
        config = os.path.join(self.tmp, "config.yaml")
        write_text(pathlib.Path(config), (
            "hot:\n  cities: []\n  interval_minutes: 10\n"
            "regular:\n  cities: []\n  interval_minutes: 60\n"
            "moscow:\n  cities: []\n  interval_minutes: 60\n"
            "night:\n  every_minutes: 60\n"))
        env = dict(os.environ, REALTOR_CONFIG=config, PYTHONUTF8="1",
                   REALTOR_RUNNER_PARENT=str(os.getpid()))
        proc = subprocess.run(
            [sys.executable, os.path.abspath(runner.__file__), "цикл"],
            cwd=HERE, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        self.assertFalse(pathlib.Path(self.data, "runner_live.json").exists())
        self.assertFalse(pathlib.Path(self.data, "run_log.json").exists())

    # --- ожидание горячего города (hot_wait) --------------------------------

    def wait_for(self, stamp, plan=None, kind="day"):
        plan = plan if plan is not None else {
            "kind": kind, "hot": [], "regular": [], "moscow": [], "intervals": {}}
        return runner.hot_wait(self.cfg, self.MOMENT, {"Одинцово": stamp}, plan)

    def test_no_wait_when_the_hot_poll_is_far_ahead(self):
        self.assertEqual(self.wait_for(self.MOMENT.timestamp() - 300), (0.0, []))

    def test_no_wait_when_hot_city_is_already_in_the_plan(self):
        plan = {"kind": "day", "hot": ["Одинцово"], "regular": [], "moscow": [],
                "intervals": {}}
        self.assertEqual(
            self.wait_for(self.MOMENT.timestamp() - 500, plan=plan), (0.0, []))

    def test_night_plan_never_waits(self):
        self.assertEqual(
            self.wait_for(self.MOMENT.timestamp() - 500, plan={"kind": "night",
                                                              "all": [], "interval": 3600.0}),
            (0.0, []))

    def test_waits_when_the_hot_poll_is_within_four_minutes(self):
        wait, cities = self.wait_for(self.MOMENT.timestamp() - 480)
        self.assertEqual(cities, ["Одинцово"])
        self.assertTrue(121 <= wait <= 126, wait)            # 120 с + 1–6 с запаса

    def test_wait_covers_the_jitter_zone(self):
        # срок прошёл, но джиттер ещё может держать город вне плана
        wait, cities = self.wait_for(self.MOMENT.timestamp() - 615)
        self.assertEqual(cities, ["Одинцово"])
        self.assertTrue(1 <= wait <= 6, wait)
        self.assertEqual(self.wait_for(self.MOMENT.timestamp() - 700), (0.0, []))

    def test_city_never_polled_is_not_waited_for(self):
        self.assertEqual(runner.hot_wait(self.cfg, self.MOMENT, {}, {
            "kind": "day", "hot": [], "regular": [], "moscow": [], "intervals": {}}),
            (0.0, []))

    def stub_cycle(self):
        polled, sleeps = [], []
        self.enterContext(mock.patch.object(
            runner, "collect",
            lambda cities, data, root, seen, cfg=None, plan=None: (
                polled.append(list(cities)) or (list(cities), {}, True))))
        self.enterContext(mock.patch.object(runner, "run_convert", lambda root: True))
        self.enterContext(mock.patch.object(
            runner, "queue_new_owners", lambda *args, **kwargs: []))
        self.enterContext(mock.patch.object(
            runner.time_mod, "sleep", lambda seconds: sleeps.append(seconds)))
        return polled, sleeps

    def test_tick_counts_as_work_when_the_hot_poll_is_close(self):
        self.write_state(Одинцово=self.MOMENT.timestamp() - 480)
        with mock.patch.object(runner.subprocess, "run") as spawn:
            self.assertTrue(runner.due_now(self.cfg, self.tmp))
        spawn.assert_not_called()

    def test_cycle_waits_for_the_hot_city_and_polls_it(self):
        # 24.12.2026: цикл, начатый за пару минут до срока опроса, шёл с
        # конвертацией 4–6 минут и отодвигал опрос; теперь такт дожидается
        self.write_state(Одинцово=self.MOMENT.timestamp() - 480)
        polled, sleeps = self.stub_cycle()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(runner.run_cycle(self.cfg, self.tmp))
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(120 <= sleeps[0] <= 126, sleeps)
        self.assertEqual(polled, [["Одинцово"]])
        self.assertIn("[ДЕНЬ] жду Одинцово: до опроса", out.getvalue())

    def test_cycle_does_not_wait_when_nothing_is_close(self):
        self.write_state(Одинцово=self.MOMENT.timestamp() - 1200)
        polled, sleeps = self.stub_cycle()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_cycle(self.cfg, self.tmp))
        self.assertEqual(sleeps, [])                       # город и так «на ход»
        self.assertEqual(polled, [["Одинцово"]])


class CollectReportCase(unittest.TestCase):
    def test_collect_reports_counters_to_the_journal(self):
        class Session:
            headers = {}

        journal = runlog.Cycle("day", ["Одинцово"], 0)
        runner._NOTE_SINK = journal
        fast = []

        def record(root, data, fresh):
            fast.append(sorted(fresh))
            return (len(fresh), 0.5)
        plan = {"kind": "day", "hot": ["Одинцово"], "regular": [],
                "moscow": [], "intervals": {"hot": 600.0, "moscow": 3600.0,
                                            "regular": 3600.0}}
        try:
            with mock.patch.object(runner, "runner_get_last", lambda root: {}), \
                    mock.patch.object(runner, "fast_enter", record), \
                    mock.patch.object(parser_cian, "region_id_for",
                                      lambda city, regions=None: REGIONS.get(city)), \
                    mock.patch.object(parser_cian, "api_blocked",
                                      lambda now=None: False), \
                    mock.patch.object(httpclient, "session",
                                      lambda *a, **k: Session()), \
                    mock.patch.object(parser_yandex, "pause",
                                      lambda *a, **k: None), \
                    mock.patch.object(parser_cian, "collect_city_api",
                                      lambda *a, **k: None), \
                    mock.patch.object(parser_cian, "UA", "test"), \
                    mock.patch.object(parser_yandex, "collect_cities",
                                      lambda targets, data, log=print, stats=None,
                                      attempted=None:
                                      stats.update(pages=4, blocked=2) or (0, 0, [])):
                with contextlib.redirect_stdout(io.StringIO()):
                    runner.collect(["Одинцово"], {"listings": {}, "owners": []},
                                   ".", set(), {"hot": {"cities": ["Одинцово"]},
                                                "yandex": {}}, plan)
        finally:
            runner._NOTE_SINK = None
        self.assertEqual(journal.report, {
            "cian_waiting": 1,          # ЦИАН по городу не ответил
            "fast_entered": 0,          # новых лотов горячего города нет
            "yandex": {"cities": 1, "pages": 4, "blocked": 2}})
        # цикл без журнала — как раньше, без отчёта (быстрый вход подменён:
        # настоящая база в каталоге проекта тестами не трогается)
        self.assertEqual(fast, [])
        with mock.patch.object(runner, "fast_enter", record), \
                contextlib.redirect_stdout(io.StringIO()):
            runner.collect(["Одинцово"], {"listings": {}, "owners": []}, ".",
                           set(), {"hot": {"cities": ["Одинцово"]}, "yandex": {}},
                           plan)


class StatusPageCase(unittest.TestCase):
    """Свой сервер на 127.0.0.1: /status по коду, /api/status открыто."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="status_")
        cls.data = os.path.join(cls.tmp, "data")
        os.makedirs(cls.data)
        cls.db = os.path.join(cls.tmp, "listings.db")
        conn = sqlite3.connect(cls.db)
        db_schema.ensure(conn)
        conn.execute(
            "INSERT INTO listings (url, city, price, rooms, total_area, address, "
            "phone, source, verdict, verdict_rules, detected_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (URL, "Одинцово", 8_500_000, "2", 54.0, "ул. Молодежная, 12",
             "+7 (916) 123-45-67", "cian", 1, "is_by_homeowner_true",
             datetime.datetime.now(datetime.timezone.utc).isoformat()))
        conn.commit()
        conn.close()

        cls.env = save_env(ENV_NAMES)
        point_journal(cls.data)
        cls.saved = {"root": webapp.ROOT, "alerts": alerts.PATH,
                     "access_db": access.DB_PATH,
                     "access_log": os.environ.get("ACCESS_LOG"),
                     "db_path": webapp.Handler.db_path,
                     "app": webapp.Handler._app}
        alerts.PATH = os.path.join(cls.data, "alerts.json")
        access.DB_PATH = os.path.join(cls.tmp, "access.db")
        os.environ["ACCESS_LOG"] = os.path.join(cls.tmp, "access_log.txt")
        webapp.ROOT = cls.tmp

        stamp = time.time() - 400
        runlog.beat(now=time.time())
        runlog.add({"kind": "start", "text": "конвейер запущен",
                    "at": runlog._stamp(stamp - 3600)})
        cycle = runlog.Cycle("day", ["Одинцово", "Химки"], 10, now=stamp)
        cycle.note("[ПРОПУСК] Химки (стр. 2): HTTP 403")
        cycle.record.update(after=12, collected=["Одинцово"], convert="ok",
                            queued=2)
        cycle.close(now=stamp + 240)
        runlog.add({"kind": "morning", "ok": True, "dur_s": 200,
                    "text": "разбор: пропущен (собирает конвейер); копия базы: ок",
                    "at": runlog._stamp(stamp - 600)})
        alerts.add("[СБОЙ] тестовая тревога <b>жирно</b>", source="morning",
                   now=stamp)
        daily_digest.write_digest({
            "at": runlog._stamp(stamp - 100), "count": 1, "total": 1,
            "over_limit": 0, "texts": [],
            "items": [{"url": URL, "city": "Одинцово", "title": "2-комн. квартира",
                       "price": 8_500_000, "rooms": "2", "area": 54.0,
                       "detected_at": None, "published_at": None}]},
            os.path.join(cls.data, "digest.json"))

        webapp.Handler.db_path = cls.db
        webapp.Handler._app = miniapp.App(cls.db, free_code=CODE, bot_token="")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        webapp.ROOT = cls.saved["root"]
        alerts.PATH = cls.saved["alerts"]
        access.DB_PATH = cls.saved["access_db"]
        webapp.Handler.db_path = cls.saved["db_path"]
        webapp.Handler._app = cls.saved["app"]
        restore_env(cls.env)
        if cls.saved["access_log"] is None:
            os.environ.pop("ACCESS_LOG", None)
        else:
            os.environ["ACCESS_LOG"] = cls.saved["access_log"]
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path, cookie=None):
        reply = localclient.request(self.port, path,
                                    headers={"Cookie": cookie} if cookie else {})
        return reply.status, reply.text(), reply.headers

    def post_form(self, path, fields):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", path,
                         body=urllib.parse.urlencode(fields).encode("utf-8"),
                         headers={"Content-Type":
                                  "application/x-www-form-urlencoded"})
            response = conn.getresponse()
            return (response.status, response.read().decode("utf-8"),
                    response.headers)
        finally:
            conn.close()

    def test_status_requires_code(self):
        status, page, headers = self.get("/status")
        self.assertEqual(status, 401)
        self.assertIn("Журнал прогонов парсера", page)
        self.assertIn('action="/status"', page)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn("тестовая тревога", page)

    def test_form_login_opens_journal(self):
        status, _, headers = self.post_form("/status", {"code": CODE})
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), "/status")
        cookie = headers.get("Set-Cookie").split(";")[0]
        status, page, _ = self.get("/status", cookie=cookie)
        self.assertEqual(status, 200)
        for text in ("<title>Журнал прогонов — realtor-service</title>",
                     "Конвейер: работает", "утренний прогон",
                     "разбор: пропущен (собирает конвейер); копия базы: ок",
                     "[ПРОПУСК] HTTP 403", "конвейер запущен",
                     "лотов 1 · собственников 1", "&lt;b&gt;жирно&lt;/b&gt;",
                     "2-комн. квартира", 'id="digest"', "прогонов 1 · сбоев 0"):
            self.assertIn(text, page, text)
        self.assertNotIn("<b>жирно</b>", page)          # тексты экранированы

    def test_wrong_code_is_shown_and_json_login_works(self):
        status, page, headers = self.post_form("/status", {"code": "неверный"})
        self.assertEqual(status, 403)
        self.assertIn("код не подошёл", page)
        self.assertIsNone(headers.get("Set-Cookie"))
        reply = localclient.request(self.port, "/status", method="POST",
                                    body={"code": CODE})
        self.assertEqual(reply.status, 200)
        self.assertTrue(reply.json()["ok"])
        self.assertIn(miniapp.COOKIE, reply.headers.get("Set-Cookie"))

    def test_api_status_is_public_and_has_no_texts(self):
        status, body, headers = self.get("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type", "").split(";")[0],
                         "application/json")
        picture = json.loads(body)
        self.assertEqual(picture["runner"]["state"], "ok")
        self.assertEqual(picture["totals"], {"runs": 1, "failed": 0, "new": 2,
                                             "queued": 2})
        self.assertEqual(picture["last_run"]["status"], "warn")
        self.assertEqual((picture["last_run"]["planned"],
                          picture["last_run"]["collected"]), (2, 1))
        self.assertEqual(picture["alert_counts"]["error"], 1)
        self.assertEqual(picture["db"], {"listings": 1, "owners": 1})
        self.assertIsNone(picture["backup_age_h"])
        for hidden in ("тестовая тревога", "HTTP 403", "notes", "жирно"):
            self.assertNotIn(hidden, body, hidden)

    def test_digest_redirects_to_journal(self):
        status, _, headers = self.get("/digest")
        self.assertEqual((status, headers.get("Location")),
                         (303, "/status#digest"))

    def test_vitrina_shows_alert_indicator(self):
        status, page, _ = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("8 500 000 ₽", page)                  # страница как была
        self.assertIn("Тревог за сутки: ошибок 1, предупреждений 0", page)
        self.assertIn('href="/status"', page)
        self.assertNotIn("тестовая тревога", page)       # витрина открыта всем

    def test_indicator_is_quiet_without_alerts(self):
        with mock.patch.object(webapp.alerts, "summary", return_value={
                "error": 0, "warn": 0, "info": 0, "last_error": None}):
            self.assertIn("Тревог за сутки нет", webapp.alert_indicator())

    def test_status_shows_disk_with_alarm_threshold(self):
        # блок «Диск» (23.12.2026): карточка диска на /status и числа в открытом
        # /api/status — занято как в df, свободно и порог тревоги
        mb = 1024 * 1024

        def measure(pct, free_mb):
            return lambda path="/": {"pct": pct, "free": free_mb * mb}

        with mock.patch.object(webapp.alerts, "disk_picture",
                               measure(85, 1500)):
            status, body, _ = self.get("/api/status")
            self.assertEqual(status, 200)
            disk = json.loads(body)["disk"]
            self.assertEqual((disk["pct"], disk["threshold"]), (85, 85))
            page = webapp.render_status(webapp.status_view(self.db, limit=5))
        self.assertIn("занято 85 % · свободно 1500 МБ", page)
        self.assertIn("порог тревоги 85 %", page)
        self.assertIn("порог достигнут", page)
        with mock.patch.object(webapp.alerts, "disk_picture", measure(40, 6000)):
            page = webapp.render_status(webapp.status_view(self.db, limit=5))
        self.assertIn("занято 40 % · свободно 6000 МБ", page)
        self.assertNotIn("порог достигнут", page)
        with mock.patch.object(webapp.alerts, "disk_picture",
                               lambda path="/": None):
            page = webapp.render_status(webapp.status_view(self.db, limit=5))
        self.assertIn("замер недоступен", page)
        # старая карточка без замера тоже рендерится
        page = webapp.render_status(webapp.runlog.view(
            os.path.join(self.data, ".."), limit=1))
        self.assertIn("замер недоступен", page)

    def test_render_is_safe_for_odd_records(self):
        picture = webapp.status_view(self.db, limit=5)
        picture["runs"] = [{"kind": "что-то новое", "at": "мимо", "status": "<x>",
                            "text": "<script>"},
                           {"kind": "cycle", "mode": "day", "planned": [],
                            "collected": ["<гор>"], "yandex": "мимо",
                            "notes": ["мимо", {"level": "<x>", "text": "<y>"}],
                            "error": "<z>", "new": "мимо", "dur_s": "мимо"}]
        picture["digest"] = {"items": [{"url": "javascript:alert(1)",
                                        "city": "<c>", "rooms": None,
                                        "area": "мимо", "price": "мимо"}]}
        page = webapp.render_status(picture)
        for raw in ("<script>", "<гор>", "<x>", "<y>", "<z>", "<c>",
                    "javascript:alert", "@RUNS@", "@STYLE@"):
            self.assertNotIn(raw, page, raw)
        self.assertIn("&lt;script&gt;", page)


if __name__ == "__main__":
    unittest.main()
