# -*- coding: utf-8 -*-
"""Буфер парсеров data/listings.json: атомарная запись и спасение обрезанного
файла (инцидент 03.12.2026: деплой перезапустил runner посреди json.dump).
Запуск: python -m unittest test_jsonstore
"""
import glob
import io
import json
import os
import contextlib
import shutil
import tempfile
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
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text[:cut])

    def test_dump_atomic_replaces_whole_file_and_leaves_no_tmp(self):
        with open(self.path + ".tmp", "w") as handle:
            handle.write("мусор от прерванной записи")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("старое")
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
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("не json вовсе")
        store = jsonstore.load_store(self.path)
        self.assertEqual(store, {"listings": {}, "owners": []})
        self.assertEqual(len(glob.glob(self.path + ".corrupt-*")), 1)
        self.assertEqual(jsonstore.load_store(self.path), store)

    def test_cyrillic_and_quotes_survive(self):
        self.truncation("y_3", 12)
        store = jsonstore.load_store(self.path)
        self.assertEqual(store["listings"]["y_1"]["raw"]["s"],
                         'текст, с "кавычками"')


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
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text[:text.index('"y_3"') + 12])
            calls = []

            def fake_collect(cities, data, root, seen):
                calls.append(sorted(data["listings"]))
                data["listings"]["y_9"] = {"url": "https://realty.yandex.ru/offer/9/"}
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
