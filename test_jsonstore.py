# -*- coding: utf-8 -*-
"""Буфер парсеров data/listings.json: атомарная запись и спасение обрезанного
файла (инцидент 03.12.2026: деплой перезапустил runner посреди json.dump).
Запуск: python -m unittest test_jsonstore
"""
import glob
import io
import inspect
import json
import os
import contextlib
import pathlib
import shutil
import tempfile
import threading
import time
import unittest

import jsonstore
import runner

STORE = {"listings": {
    "y_1": {"url": "https://realty.yandex.ru/offer/1/", "city": "Одинцово",
            "raw": {"a": [1, 2, 3], "s": "текст, с \"кавычками\""}},
    "111": {"url": "https://www.cian.ru/sale/flat/111/", "city": "Одинцово"},
    "y_3": {"url": "https://realty.yandex.ru/offer/3/", "city": "Москва",
            "description": "объединённые sanitized-код, вехи"},
}, "owners": ["111"]}


class JsonStoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jsonstore_")
        self.path = os.path.join(self.tmp, "listings.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def truncation(self, key, at):
        """Хранилище, обрезанное в записи key на at знаков позже её начала —
        как после kill во время json.dump."""
        text = json.dumps(STORE, ensure_ascii=False)
        cut = text.index('"%s"' % key) + at
        pathlib.Path(self.path).write_text(text[:cut], encoding="utf-8")

    def test_dump_atomic_replaces_whole_file_and_leaves_no_tmp(self):
        pathlib.Path(self.path + ".tmp").write_text("мусор от прерванной записи")
        pathlib.Path(self.path).write_text("старое", encoding="utf-8")
        jsonstore.dump_atomic(self.path, STORE, indent=1)
        self.assertEqual(jsonstore.load_store(self.path), STORE)
        self.assertEqual(glob.glob(self.path + "*"), [self.path])

    def test_missing_file_is_empty_store(self):
        self.assertEqual(jsonstore.load_store(self.path),
                         {"listings": {}, "owners": []})

    def test_truncated_file_keeps_whole_records(self):
        for at in (5, 12, 60):
            self.truncation("y_3", at)
            messages = []
            store = jsonstore.load_store(
                self.path, messages.append)
            self.assertEqual(sorted(store["listings"]), ["111", "y_1"], at)
            self.assertEqual(store["listings"]["y_1"], STORE["listings"]["y_1"])
            self.assertIn("спасено записей 2", messages[0])
            # файл на месте уже целый, обрывок — рядом
            self.assertEqual(jsonstore.load_store(self.path), store)
            leftovers = [name for name in glob.glob(self.path + ".corrupt-*")]
            self.assertEqual(len(leftovers), 1, at)
            for name in leftovers:
                os.remove(name)

    def test_cut_inside_first_record_saves_nothing(self):
        self.truncation("y_1", 20)
        store = jsonstore.load_store(self.path)
        self.assertEqual(store, {"listings": {}, "owners": []})
        self.assertEqual(len(glob.glob(self.path + ".corrupt-*")), 1)
        self.assertEqual(jsonstore.load_store(self.path), store)

    def test_garbage_file_is_kept_aside(self):
        pathlib.Path(self.path).write_text("не json вовсе", encoding="utf-8")
        store = jsonstore.load_store(self.path)
        self.assertEqual(store, {"listings": {}, "owners": []})
        self.assertEqual(len(glob.glob(self.path + ".corrupt-*")), 1)
        self.assertEqual(jsonstore.load_store(self.path), store)

    def test_cyrillic_and_quotes_survive(self):
        self.truncation("y_3", 12)
        store = jsonstore.load_store(self.path)
        self.assertEqual(store["listings"]["y_1"]["raw"]["s"],
                         'текст, с "кавычками"')


class ConcurrentWritersCase(unittest.TestCase):
    """Два писателя одного буфера (10.12.2026: конвейер и утренний прогон
    закончили запись одновременно — на месте оказался нечитаемый файл)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jsonstore_race_")
        self.path = os.path.join(self.tmp, "listings.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def payload(tag, size):
        text = "описание объявления, %s %d " % (tag, size) * 60
        return {"listings": {"%s_%d" % (tag, i): {"city": "Одинцово",
                                                  "description": text}
                             for i in range(size)},
                "owners": []}

    def test_two_writers_at_once_leave_a_whole_file(self):
        first = self.payload("a", 3000)
        second = self.payload("b", 4500)
        for _ in range(3):
            errors, start = [], threading.Barrier(2)

            def write(obj):
                try:
                    start.wait(timeout=10)
                    jsonstore.dump_atomic(self.path, obj)
                except Exception as error:  # у второго забрали его файл
                    errors.append(error)

            threads = [threading.Thread(target=write, args=(obj,))
                       for obj in (first, second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            self.assertEqual(errors, [])
            with open(self.path, encoding="utf-8") as handle:
                store = json.load(handle)
            self.assertIn(store, (first, second))
            self.assertEqual(glob.glob(self.path + "*"), [self.path])

    def test_tmp_of_killed_writer_is_removed(self):
        # прежнее общее имя .tmp; файл писателя, убитого час назад посреди
        # записи (перезапуск деплоя); файл соседа, который дописывает сейчас
        legacy = pathlib.Path(self.path + ".tmp")
        stale = pathlib.Path("%s.999999.0.tmp" % self.path)
        fresh = pathlib.Path("%s.999998.0.tmp" % self.path)
        for item in (legacy, stale, fresh):
            item.write_text("обрывок", encoding="utf-8")
        old = time.time() - 3600
        os.utime(stale, (old, old))
        jsonstore.dump_atomic(self.path, STORE)
        self.assertFalse(legacy.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(jsonstore.load_store(self.path), STORE)


class RunnerCycleCase(unittest.TestCase):
    """Цикл runner не падает на обрезанном буфере и чинит его сам."""

    def test_run_cycle_survives_truncated_store(self):
        tmp = tempfile.mkdtemp(prefix="runner_fix_")
        saved = {name: getattr(runner, name) for name in (
            "collect", "run_convert", "queue_new_owners", "runner_get_last",
            "runner_set_last", "cycle_plan")}
        try:
            os.makedirs(os.path.join(tmp, "data"))
            path = os.path.join(tmp, "data", "listings.json")
            text = json.dumps(STORE, ensure_ascii=False)
            pathlib.Path(path).write_text(
                text[:text.index('"y_3"') + 12], encoding="utf-8")
            calls = []

            def fake_collect(cities, data, root, seen, cfg=None, plan=None, now=None):
                calls.append(sorted(data["listings"]))
                data["listings"]["y_9"] = {"url": "https://realty.yandex.ru/offer/9/"}
                return cities, {}, True
            runner.collect = fake_collect
            runner.run_convert = lambda root: True
            runner.queue_new_owners = lambda *args, **kwargs: None
            runner.runner_get_last = lambda root: {}
            runner.runner_set_last = lambda root, state: None
            runner.cycle_plan = lambda cfg, now, last: {
                "kind": "day", "hot": ["Одинцово"], "regular": [], "moscow": [],
                "intervals": {}}
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertTrue(runner.run_cycle({}, tmp))
            # сбор получил спасённые записи, после цикла файл целый
            self.assertEqual(calls, [["111", "y_1"]])
            with open(path, encoding="utf-8") as handle:
                store = json.load(handle)
            self.assertEqual(sorted(store["listings"]), ["111", "y_1", "y_9"])
            self.assertIn("АВАРИЯ", out.getvalue())
            self.assertEqual(len(glob.glob(path + ".corrupt-*")), 1)
        finally:
            for name, value in saved.items():
                setattr(runner, name, value)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_run_cycle_frees_the_buffer_before_conversion(self):
        # VPS (890 МБ): конвейер держал свою копию буфера, пока конвертер
        # читал вторую, — сайт замирал на пересчёте вердиктов (10–16.12.2026).
        # Конвертеру копия цикла не нужна: буфер уже записан на диск.
        saved = {name: getattr(runner, name) for name in (
            "collect", "run_convert", "queue_new_owners", "runner_get_last",
            "runner_set_last", "cycle_plan")}
        tmp = tempfile.mkdtemp(prefix="runner_free_")
        try:
            held = []

            def fake_collect(cities, data, root, seen, cfg=None, plan=None):
                data["listings"]["y_9"] = {"url": "https://realty.yandex.ru/offer/9/"}
                return cities, {}, True

            def fake_convert(root):
                cycle = inspect.currentframe().f_back
                held.append([name for name in ("raw", "data", "seen")
                             if cycle.f_locals.get(name)])
                return True

            runner.collect = fake_collect
            runner.run_convert = fake_convert
            runner.queue_new_owners = lambda *args, **kwargs: None
            runner.runner_get_last = lambda root: {}
            runner.runner_set_last = lambda root, state: None
            runner.cycle_plan = lambda cfg, now, last: {
                "kind": "day", "hot": ["Одинцово"], "regular": [], "moscow": [],
                "intervals": {}}
            self.assertTrue(runner.run_cycle({}, tmp))
            with open(os.path.join(tmp, "data", "listings.json"),
                      encoding="utf-8") as handle:
                self.assertEqual(list(json.load(handle)["listings"]), ["y_9"])
            self.assertEqual(held, [[]])
        finally:
            for name, value in saved.items():
                setattr(runner, name, value)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
