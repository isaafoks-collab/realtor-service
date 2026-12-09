# -*- coding: utf-8 -*-
"""Тесты daily_digest — утренняя сводка на сайт (09.12.2026; прежде — в
Telegram, план 2026-11-10-daily-digest-telegram.md)."""
import contextlib
import datetime
import io
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest

import alerts
import db_schema
import daily_digest


def insert_listing(conn, url, is_owner=1, price=7900000, city="Голицыно",
                   rooms="2-комн.", area=54.0, hours_ago=1, sent_at=None,
                   verdict=None):
    # Фаза 3: дайджест выбирает по verdict, а не по is_owner. В старых
    # сценариях is_owner=1 означал собственника — вердикт ставим согласованно.
    if verdict is None:
        verdict = 1 if is_owner == 1 else 2
    now = datetime.datetime.now(datetime.timezone.utc)
    detected = (now - datetime.timedelta(hours=hours_ago)).isoformat()
    conn.execute(
        "INSERT INTO listings (url, city, title, price, rooms, area, "
        " is_owner, verdict, first_seen, last_seen, detected_at, sent_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (url, city, "t", price, rooms, area, is_owner, verdict,
         detected, detected, detected, sent_at))
    conn.commit()


def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    db_schema.ensure(conn)
    return conn, path


def unsent(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM listings WHERE sent_at IS NOT NULL").fetchone()[0]


class TestSelectNewFilters(unittest.TestCase):
    def test_select_new_filters(self):
        conn, _ = temp_db()
        insert_listing(conn, "https://cian.ru/good", is_owner=1,
                       price=1000000, hours_ago=1)
        insert_listing(conn, "https://cian.ru/agent", is_owner=0,
                       price=2000000, hours_ago=1)
        insert_listing(conn, "https://cian.ru/sent", is_owner=1,
                       price=3000000, hours_ago=1, sent_at="t")
        insert_listing(conn, "https://cian.ru/old", is_owner=1,
                       price=4000000, hours_ago=48)
        insert_listing(conn, "https://cian.ru/noprice", is_owner=1,
                       price=None, hours_ago=1)
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(hours=24)).isoformat()
        rows, total = daily_digest.select_new(conn, since)
        urls = [r[0] for r in rows]
        self.assertEqual(urls, ["https://cian.ru/good"])
        self.assertEqual(total, 1)
        # у строки есть моменты обнаружения и публикации (для карточки сводки)
        self.assertEqual(len(rows[0]), 8)
        self.assertIsNotNone(rows[0][6])
        conn.close()


class TestBuildText(unittest.TestCase):
    def test_build_text(self):
        rows = [("https://x.ru/1", "Абхазия", "t", 7900000, "2-комн.", 54.0),
                ("https://x.ru/2", "Боброво", "t", 1234567, None, None),
                ("https://x.ru/3", "Абхазия", "t", None, "1-комн.", 30.0)]
        texts, chunks_urls = daily_digest.build_text(rows)
        self.assertEqual(len(texts), 1)
        self.assertIn("https://x.ru/1", texts[0])
        self.assertIn("7 900 000 ₽", texts[0])
        self.assertNotIn("None", texts[0])
        self.assertEqual(chunks_urls, [["https://x.ru/1",
                                        "https://x.ru/3",
                                        "https://x.ru/2"]])
        # города сгруппированы: оба «Абхазия» подряд (1 и 3), потом Боброво
        i1, i2, i3 = (texts[0].index("https://x.ru/%d" % i) for i in (1, 2, 3))
        self.assertTrue(i1 < i3 < i2)
        self.assertLessEqual(len(texts[0]), daily_digest.CHUNK_LIMIT)

    def test_chunking_limit(self):
        long_url = "https://cian.ru/lot/" + "x" * 90
        rows = [(long_url + str(i), "Город%d" % (i % 7), "t", 1000000 + i,
                 "2-комн.", 50.0) for i in range(60)]
        texts, chunks_urls = daily_digest.build_text(rows)
        self.assertGreater(len(texts), 1)
        for text in texts:
            self.assertLessEqual(len(text), daily_digest.CHUNK_LIMIT)
            self.assertTrue(text.startswith("Свежие собственники"))
        self.assertEqual(sum(len(u) for u in chunks_urls), 60)

    def test_build_digest_items_and_over_limit(self):
        rows = [("https://x.ru/1", "Абхазия", "t", 7900000, "2-комн.", 54.0,
                 "2026-12-09T03:00:00+00:00", "2026-12-08T20:00:00+03:00")]
        digest = daily_digest.build_digest(rows, 3, "2026-12-09T04:00:00+00:00")
        self.assertEqual(digest["count"], 1)
        self.assertEqual(digest["over_limit"], 2)
        self.assertEqual(digest["items"][0]["url"], "https://x.ru/1")
        self.assertEqual(digest["items"][0]["published_at"],
                         "2026-12-08T20:00:00+03:00")
        self.assertEqual(digest["texts"], daily_digest.build_text(rows)[0])
        # короткая строка (шесть полей) тоже собирается в карточку
        short = daily_digest.build_digest([rows[0][:6]], 1, "t")
        self.assertIsNone(short["items"][0]["published_at"])
        self.assertEqual(short["items"][0]["price"], 7900000)


class DigestCase(unittest.TestCase):
    """Прогон сводки с временными файлами: база, сводка и лента тревог."""

    def setUp(self):
        self.conn, self.db_path = temp_db()
        self.tmp = tempfile.mkdtemp(prefix="digest_")
        self.digest_path = os.path.join(self.tmp, "data", "digest.json")
        self.alerts_path = os.path.join(self.tmp, "alerts.json")
        self.saved = (daily_digest.DB_PATH, daily_digest.DIGEST_PATH,
                      alerts.PATH)
        daily_digest.DB_PATH = self.db_path
        daily_digest.DIGEST_PATH = self.digest_path
        alerts.PATH = self.alerts_path

    def tearDown(self):
        (daily_digest.DB_PATH, daily_digest.DIGEST_PATH,
         alerts.PATH) = self.saved
        self.conn.close()
        os.remove(self.db_path)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, argv=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = daily_digest.main([] if argv is None else argv)
        return code, buf.getvalue()


class TestEmptySelection(DigestCase):
    def test_no_new_lots_keeps_previous_digest(self):
        code, output = self.run_main()
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.digest_path))
        self.assertIn("0", output)
        self.assertEqual(alerts.load(self.alerts_path), [])


class TestWriteFail(DigestCase):
    def test_write_fail_exit_1_alert_and_no_sent(self):
        insert_listing(self.conn, "https://cian.ru/fail")
        # на месте каталога — обычный файл: сводку записать некуда
        blocker = os.path.join(self.tmp, "data")
        pathlib.Path(blocker).write_text("x", encoding="utf-8")
        daily_digest.DIGEST_PATH = os.path.join(blocker, "digest.json")
        code, output = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("не записалась", output)
        feed = alerts.load(self.alerts_path)
        self.assertEqual(len(feed), 1)
        self.assertIn("СБОЙ", feed[0]["text"])
        self.assertEqual(feed[0]["source"], "digest")
        self.assertEqual(unsent(self.conn), 0)

    def test_failure_text_goes_to_log_and_alert_without_token(self):
        # 03.12.2026: текст ошибки мог нести адрес запроса с токеном; теперь
        # журнал и лента тревог получают его с маской.
        insert_listing(self.conn, "https://cian.ru/fail")
        tail = "".join(chr(ord("A") + i % 26) for i in range(35))
        token = "123456789:" + tail
        saved = daily_digest.write_digest

        def broken(digest, path=None):
            raise ConnectionError(
                "Max retries exceeded with url: /bot%s/sendMessage" % token)

        daily_digest.write_digest = broken
        try:
            code, output = self.run_main()
        finally:
            daily_digest.write_digest = saved
        self.assertEqual(code, 1)
        feed = alerts.load(self.alerts_path)
        self.assertEqual(len(feed), 1)
        for text in (output, feed[0]["text"]):
            self.assertNotIn(token, text)
            self.assertIn("<скрыт>", text)
            self.assertIn("ConnectionError", text)
        self.assertEqual(unsent(self.conn), 0)


class TestMarkSentAndQueue(DigestCase):
    def test_mark_sent_and_queue(self):
        insert_listing(self.conn, "https://cian.ru/one")
        insert_listing(self.conn, "https://cian.ru/two", city="Боброво")
        self.conn.execute(
            "INSERT INTO notify_queue (url, category, chat_id, created_at) "
            "VALUES (?,?,?,?)", ("https://cian.ru/one", "2-комн.", "1", "t1"))
        self.conn.commit()
        code, output = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("/digest", output)
        for url in ("https://cian.ru/one", "https://cian.ru/two"):
            sent = self.conn.execute(
                "SELECT sent_at FROM listings WHERE url=?",
                (url,)).fetchone()[0]
            self.assertIsNotNone(sent)
        self.assertEqual(len(db_schema.pending(self.conn)), 0)
        digest = daily_digest.load_digest(self.digest_path)
        self.assertEqual(digest["count"], 2)
        self.assertEqual(digest["total"], 2)
        self.assertEqual(digest["over_limit"], 0)
        self.assertEqual(sorted(item["url"] for item in digest["items"]),
                         ["https://cian.ru/one", "https://cian.ru/two"])
        self.assertEqual(len(digest["texts"]), 1)
        self.assertIn("https://cian.ru/one", digest["texts"][0])
        # повторный прогон: лот уже был в сводке, новых нет — файл не меняется
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(daily_digest.load_digest(self.digest_path), digest)

    def test_limit_leaves_the_rest_for_next_digest(self):
        insert_listing(self.conn, "https://cian.ru/one")
        insert_listing(self.conn, "https://cian.ru/two", city="Боброво")
        code, output = self.run_main(["--limit", "1"])
        self.assertEqual(code, 0)
        self.assertIn("сверх лимита 1", output)
        digest = daily_digest.load_digest(self.digest_path)
        self.assertEqual((digest["count"], digest["over_limit"]), (1, 1))
        self.assertEqual(unsent(self.conn), 1)


class TestLoadDigest(unittest.TestCase):
    def test_missing_or_broken_file_is_none(self):
        tmp = tempfile.mkdtemp(prefix="digest_")
        try:
            target = os.path.join(tmp, "digest.json")
            self.assertIsNone(daily_digest.load_digest(target))
            pathlib.Path(target).write_text("{не json", encoding="utf-8")
            self.assertIsNone(daily_digest.load_digest(target))
            # файл без карточек — тоже «сводки нет»
            pathlib.Path(target).write_text('{"at": "t"}', encoding="utf-8")
            self.assertIsNone(daily_digest.load_digest(target))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
