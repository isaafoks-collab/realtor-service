# -*- coding: utf-8 -*-
"""Тесты ленты тревог сайта (alerts.py, 09.12.2026)."""
import os
import pathlib
import shutil
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
