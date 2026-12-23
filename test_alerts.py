# -*- coding: utf-8 -*-
"""Тесты ленты тревог сайта (alerts.py, 09.12.2026)."""
import collections
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

import alerts

HOUR = 3600
T0 = 1765243200.0          # 2026-12-09T04:00:00Z


class AlertsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="alerts_")
        self.saved = alerts.PATH
        alerts.PATH = os.path.join(self.tmp, "data", "alerts.json")

    def tearDown(self):
        alerts.PATH = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestAdd(AlertsCase):
    def test_missing_file_is_empty(self):
        self.assertEqual(alerts.load(), [])
        self.assertEqual(alerts.latest(), [])
        self.assertEqual(alerts.summary(now=T0),
                         {"error": 0, "warn": 0, "info": 0, "last_error": None})

    def test_add_and_order(self):
        first = alerts.add("прогон сломан", source="runner", now=T0)
        second = alerts.add("капча", level="warn", source="cian", now=T0 + 60)
        self.assertEqual((first["id"], second["id"]), (1, 2))
        self.assertEqual(first["level"], "error")
        self.assertEqual([item["id"] for item in alerts.load()], [1, 2])
        # от новых к старым; фильтр по уровню
        self.assertEqual([item["id"] for item in alerts.latest()], [2, 1])
        self.assertEqual([item["id"] for item in alerts.latest(level="error")],
                         [1])
        self.assertEqual(alerts.latest(limit=1)[0]["id"], 2)
        # неизвестный уровень считается ошибкой
        self.assertEqual(alerts.add("что-то", level="oops")["level"], "error")

    def test_repeat_bumps_counter_then_new_record(self):
        alerts.add("капча", source="cian", now=T0)
        again = alerts.add("капча", source="cian", now=T0 + 10 * 60)
        self.assertEqual(again["id"], 1)
        self.assertEqual(again["repeats"], 1)
        self.assertEqual(len(alerts.load()), 1)
        # тот же текст, но другой источник или уровень — отдельная запись
        alerts.add("капча", source="yandex", now=T0 + 11 * 60)
        alerts.add("капча", level="warn", source="cian", now=T0 + 12 * 60)
        self.assertEqual(len(alerts.load()), 3)
        # окно повторов прошло — новая запись
        late = alerts.add("капча", source="cian", now=T0 + 2 * HOUR)
        self.assertEqual(late["id"], 4)
        self.assertEqual(late["repeats"], 0)

    def test_limit_keeps_last(self):
        saved = alerts.LIMIT
        alerts.LIMIT = 5
        try:
            for i in range(8):
                alerts.add("тревога %d" % i, now=T0 + i)
            self.assertEqual([item["id"] for item in alerts.load()],
                             [4, 5, 6, 7, 8])
        finally:
            alerts.LIMIT = saved

    def test_bad_file_is_replaced(self):
        pathlib.Path(alerts.PATH).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(alerts.PATH).write_text("{не json", encoding="utf-8")
        self.assertEqual(alerts.load(), [])
        pathlib.Path(alerts.PATH).write_text('{"not": "a list"}', encoding="utf-8")
        self.assertEqual(alerts.load(), [])
        record = alerts.add("нормальная", now=T0)
        self.assertEqual(alerts.load(), [record])

    def test_text_is_redacted(self):
        tail = "".join(chr(ord("A") + i % 26) for i in range(35))
        token = "123456789:" + tail
        record = alerts.add("сбой запроса /bot%s/sendMessage" % token)
        self.assertNotIn(token, record["text"])
        self.assertIn("<скрыт>", record["text"])


class TestSummary(AlertsCase):
    def test_counts_last_day_and_last_error(self):
        alerts.add("старая ошибка", source="runner", now=T0 - 30 * HOUR)
        alerts.add("капча", level="warn", source="cian", now=T0 - 2 * HOUR)
        alerts.add("прогон сломан", source="runner", now=T0 - HOUR)
        alerts.add("сводка", level="info", source="digest", now=T0 - 10)
        result = alerts.summary(now=T0)
        self.assertEqual((result["error"], result["warn"], result["info"]),
                         (1, 1, 1))
        self.assertEqual(result["last_error"]["text"], "прогон сломан")
        # повтор старой тревоги внутри окна относит её к «сейчас»
        alerts.add("старая ошибка", source="runner", now=T0 - 5)
        result = alerts.summary(now=T0)
        self.assertEqual(result["error"], 2)
        self.assertEqual(result["last_error"]["text"], "старая ошибка")


class TestDisk(AlertsCase):
    """Порог тревоги по диску 85 % (блок «Диск», решение мастера 17.12.2026)."""
    MB = 1024 * 1024

    def usage(self, used_mb, free_mb):
        usage = collections.namedtuple("usage", "total used free")
        return usage((used_mb + free_mb) * self.MB, used_mb * self.MB,
                     free_mb * self.MB)

    def check(self, used_mb, free_mb, **kwargs):
        with mock.patch.object(alerts.shutil, "disk_usage",
                               lambda path: self.usage(used_mb, free_mb)):
            return alerts.check_disk(**kwargs)

    def test_percent_counts_like_df(self):
        # df округляет вверх: 84,1 % занятого показывается как 85 %
        self.assertEqual(self.check(8500, 1500)[0]["pct"], 85)
        self.assertEqual(self.check(8410, 1590)[0]["pct"], 85)
        self.assertEqual(self.check(8400, 1600)[0]["pct"], 84)
        self.assertEqual(self.check(8500, 1500)[0]["free"], 1500 * self.MB)

    def test_below_threshold_is_silent(self):
        picture, record = self.check(7800, 1580)
        self.assertEqual((picture["pct"], record), (84, None))
        self.assertEqual(alerts.load(), [])

    def test_threshold_puts_one_warning_with_repeats(self):
        picture, record = self.check(7903, 1478, now=T0)
        self.assertEqual((picture["pct"], record["level"], record["source"]),
                         (85, "warn", "disk"))
        self.assertEqual(record["text"],
                         "диск занят на 85 % (свободно ≈1500 МБ) — "
                         "порог тревоги 85 %")
        # почасовая проверка при том же проценте растит счётчик, а не ленту
        for hours in (1, 2, 3):
            again = self.check(7903, 1478, now=T0 + hours * HOUR)
            self.assertEqual((again[1]["id"], again[1]["repeats"]), (1, hours))
        self.assertEqual(len(alerts.load()), 1)
        # свободное место меняется в пределах ста МБ — текст тот же
        self.assertEqual(self.check(7903, 1460, now=T0 + 4 * HOUR)[1]["id"], 1)
        # новый процент — новая запись
        grown = self.check(7990, 1391, now=T0 + 4 * HOUR)[1]
        self.assertEqual((grown["id"], grown["text"][:18]), (2, "диск занят на 86 %"))
        # окно повторов (25 часов) прошло — снова новая запись с нулём
        late = self.check(7903, 1478, now=T0 + 30 * HOUR)[1]
        self.assertEqual((late["id"], late["repeats"]), (3, 0))

    def test_other_threshold_and_error(self):
        record = self.check(6000, 4000, threshold=50, now=T0)[1]
        self.assertIn("порог тревоги 50 %", record["text"])
        self.assertEqual(record["level"], "warn")

        def broken(path):
            raise OSError("нет диска")

        with mock.patch.object(alerts.shutil, "disk_usage", broken):
            self.assertEqual(alerts.check_disk(), (None, None))
        self.assertEqual(len(alerts.load()), 1)


if __name__ == "__main__":
    unittest.main()
