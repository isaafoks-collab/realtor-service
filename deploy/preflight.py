#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Предполётная проверка перед деплоем. Только локальное: без сервера и сети.

    python deploy/preflight.py            # все проверки + чек-лист мастера
    python deploy/preflight.py --quick    # без запуска webapp и подпроцессов

Что проверяет (код выхода 1, если есть FAIL):
  импорты модулей runtime; схема БД идемпотентна (ensure дважды) и содержит
  все таблицы; owner_rules.json загружается, шаблоны компилируются;
  в отслеживаемых файлах нет токенов ботов и не отслеживается ни одна *.db;
  deploy-vps.yml исключает из rsync --delete файлы WAL, access.db, venv;
  webapp стартует на пустой базе и отвечает /healthz, /app, /api/app/me;
  CLI дедупа запускается из корня репозитория; модули ночного цикла
  компилируются.

Чек-лист в конце — то, что проверка сделать не может (решения и руки мастера).
"""
import argparse
import importlib
import json
import os
import py_compile
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

RUNTIME_MODULES = (
    "db_schema", "contacts", "enrich", "geo", "owner_classifier", "mark_call",
    "jsonstore", "json_to_db", "webapp", "miniapp", "daily_digest", "runner",
    "vitrina_gen", "access", "warm_leads", "lead_link", "sources", "sources.base",
    "sources.dedup", "sources.cian", "sources.yandex", "sources.telegram",
    "sources.vk", "sources.social",
)
NIGHT_CYCLE_FILES = ("json_to_db.py", "parser_cian.py", "parser_yandex.py",
                     "jsonstore.py", "owner_classifier.py", "db_schema.py")
EXPECTED_TABLES = ("listings", "notify_queue", "raw_listings", "listing_sources",
                   "source_health", "price_history", "call_log",
                   "contact_view_log")
REQUIRED_EXCLUDES = ("listings.db-wal", "listings.db-shm", "access.db", "venv/",
                     "warm_leads.db*", "listings.db")
BOT_TOKEN_RE = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")

MANUAL_CHECKLIST = (
    ("Push = деплой", "workflow deploy-vps срабатывает от push в main; коммиты "
     "F2–F7 задели bot.py, db_schema.py, json_to_db.py, runner.py и deploy/ — "
     "первый же push мастера запустит деплой."),
    ("Бэкап на сервере", "перед первым деплоем: python db_backup.py listings.db "
     "data/listings_backup.sqlite (restore-проверка) — на VPS."),
    ("WAL на сервере", "после деплоя убедиться, что listings.db-wal и -shm на "
     "месте: ls -la /opt/realtor-service/listings.db*"),
    ("Первый прогон", "journalctl -u realtor-runner -n 60 и morning-прогон: "
     "в json_to_db должна быть строка «verdict: проверено=…»."),
    ("Дайджест", "первый утренний: «Свежие собственники» — только verdict=1; "
     "в логе «[СВОДКА] отправлено: N лотов»."),
    ("Mini App в Telegram", "webapp ставится деплоем на 127.0.0.1:8000 "
     "(bootstrap-vps.sh); для Telegram нужны HTTPS-адрес (домен + сертификат — "
     "за мастером), nginx по черновику и кнопка меню бота на /app."),
    ("Код доступа Mini App", "FREE_CODE — секрет GitHub (деплой пишет его в "
     "/etc/realtor/env) и строка в токены.txt для ботов на ноутбуке; без него "
     "вход по коду закрыт и в боте, и в Mini App."),
    ("Проверка сайта", "workflow site-check каждые 30 минут ходит на "
     "https://techspendaudit.com (живость, база, свежесть, поиск, Mini App): "
     "красный прогон — письмо от GitHub."),
    ("Telegram-каналы", "с сервера: curl -m 15 -o /dev/null -w '%{http_code}\\n' "
     "https://t.me/s/odiapartsale — прямой t.me или RSS-прокси решает мастер."),
    ("ВКонтакте", "токен сообщества в VK_TOKEN + id групп в "
     "data/social_channels.yml — без этого источник blocked:needs_token."),
    ("F2-источники", "адаптеры sources/ не встроены в расписание: применяются "
     "вручную python sources/dedup.py --apply. Решение о встраивании — за мастером."),
)


class Report:
    def __init__(self):
        self.fails = 0
        self.warns = 0

    def ok(self, name, detail=""):
        print("[OK]   %s%s" % (name, (": " + detail) if detail else ""))

    def fail(self, name, detail=""):
        self.fails += 1
        print("[FAIL] %s%s" % (name, (": " + detail) if detail else ""))

    def warn(self, name, detail=""):
        self.warns += 1
        print("[WARN] %s%s" % (name, (": " + detail) if detail else ""))


def check_imports(report):
    missing = []
    for name in RUNTIME_MODULES:
        try:
            importlib.import_module(name)
        except Exception as error:  # noqa: BLE001 - любая ошибка импорта важна
            missing.append("%s (%s: %s)" % (name, type(error).__name__, error))
    if missing:
        report.fail("импорты", "; ".join(missing))
    else:
        report.ok("импорты", "%d модулей" % len(RUNTIME_MODULES))


def check_schema(report):
    tmp = tempfile.mkdtemp(prefix="preflight_")
    try:
        conn = sqlite3.connect(os.path.join(tmp, "t.db"))
        import db_schema
        db_schema.ensure(conn)
        db_schema.ensure(conn)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        gone = [name for name in EXPECTED_TABLES if name not in tables]
        if gone:
            report.fail("схема", "нет таблиц: %s" % ", ".join(gone))
        else:
            report.ok("схема", "%d таблиц, ensure идемпотентен" % len(tables))
    except Exception as error:  # noqa: BLE001
        report.fail("схема", "%s: %s" % (type(error).__name__, error))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_rules(report):
    try:
        import owner_classifier
        rules = owner_classifier.load_rules()
        patterns = 0
        for group in (rules.get("text_agent") or {}).values():
            for pattern in group.get("patterns") or []:
                owner_classifier._pattern(pattern)
                patterns += 1
        owner_classifier.hard_rule_names(rules)
        report.ok("правила", "version=%s, шаблонов %d" % (rules.get("version"), patterns))
    except Exception as error:  # noqa: BLE001
        report.fail("правила", "%s: %s" % (type(error).__name__, error))


def tracked_files():
    proc = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                          capture_output=True)
    if proc.returncode != 0:
        return None
    return [name for name in proc.stdout.decode("utf-8", "replace").split("\0")
            if name]


def find_bot_tokens(text):
    """Токены ботов Telegram в тексте (для тестов и проверки репозитория)."""
    return BOT_TOKEN_RE.findall(text)


def check_secrets(report):
    names = tracked_files()
    if names is None:
        report.warn("секреты", "git недоступен — пропуск")
        return
    leaks, databases = [], []
    for name in names:
        if name.lower().endswith((".db", ".sqlite", ".sqlite3")):
            databases.append(name)
        path = os.path.join(ROOT, name)
        try:
            if os.path.getsize(path) > 2_000_000:
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                found = find_bot_tokens(handle.read())
        except OSError:
            continue
        if found:
            leaks.append(name)
    if leaks:
        report.fail("секреты", "похоже на токен бота: %s" % ", ".join(leaks))
    else:
        report.ok("секреты", "токенов ботов в %d отслеживаемых файлах нет" % len(names))
    if databases:
        report.fail("базы в git", "отслеживаются: %s" % ", ".join(databases))
    else:
        report.ok("базы в git", "ни одной *.db не отслеживается")


def check_workflow(report):
    path = os.path.join(ROOT, ".github", "workflows", "deploy-vps.yml")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as error:
        report.fail("deploy-vps.yml", str(error))
        return
    if "--delete" not in text:
        report.ok("deploy-vps.yml", "без --delete — исключения не нужны")
        return
    sync = text.split("rsync", 1)[1].split("./", 1)[0] if "rsync" in text else ""
    gone = [item for item in REQUIRED_EXCLUDES
            if ('--exclude "%s"' % item) not in sync]
    if gone:
        report.fail("deploy-vps.yml", "--delete без исключений: %s" % ", ".join(gone))
    else:
        report.ok("deploy-vps.yml", "rsync --delete защищает %d путей" % len(REQUIRED_EXCLUDES))


def check_webapp(report):
    import db_schema
    import webapp
    tmp = tempfile.mkdtemp(prefix="preflight_web_")
    server = None
    try:
        db = os.path.join(tmp, "listings.db")
        # Как в webapp.main(): схема применяется до первого запроса.
        conn = sqlite3.connect(db)
        db_schema.ensure(conn)
        conn.close()
        webapp.Handler.db_path = db
        webapp.Handler._app = None
        server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        codes = []
        for path in ("/healthz", "/app", "/api/app/me", "/api/search?limit=1"):
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d%s" % (port, path), timeout=15) as response:
                codes.append((path, response.status))
        bad = [item for item in codes if item[1] != 200]
        if bad:
            report.fail("webapp", "не 200: %s" % bad)
        else:
            report.ok("webapp", "на пустой базе отвечают %s" % ", ".join(
                item[0] for item in codes))
    except Exception as error:  # noqa: BLE001
        report.fail("webapp", "%s: %s" % (type(error).__name__, error))
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def check_cli(report):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for args in (("sources/dedup.py", "--help"), ("mark_call.py", "--help"),
                 ("owner_classifier.py", "--help")):
        proc = subprocess.run([sys.executable, *args], cwd=ROOT, env=env,
                              capture_output=True, timeout=120)
        if proc.returncode != 0:
            report.fail("CLI", "%s: код %s" % (" ".join(args), proc.returncode))
            return
    report.ok("CLI", "dedup.py, mark_call.py, owner_classifier.py запускаются из корня")


def check_compile(report):
    broken = []
    for name in NIGHT_CYCLE_FILES:
        try:
            py_compile.compile(os.path.join(ROOT, name), doraise=True)
        except Exception as error:  # noqa: BLE001
            broken.append("%s (%s)" % (name, error))
    if broken:
        report.fail("ночной цикл", "; ".join(broken))
    else:
        report.ok("ночной цикл", "%d файлов компилируются" % len(NIGHT_CYCLE_FILES))


def run(quick=False):
    report = Report()
    check_compile(report)
    check_imports(report)
    check_schema(report)
    check_rules(report)
    check_secrets(report)
    check_workflow(report)
    if not quick:
        check_cli(report)
        check_webapp(report)
    return report


def print_checklist():
    print("\nЧек-лист мастера (проверка сделать не может):")
    for number, (title, body) in enumerate(MANUAL_CHECKLIST, 1):
        print("  %d. %s — %s" % (number, title, body))


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--no-checklist", action="store_true")
    args = ap.parse_args(argv)
    report = run(quick=args.quick)
    print("\nИтог: FAIL=%d, WARN=%d" % (report.fails, report.warns))
    if not args.no_checklist:
        print_checklist()
    return 1 if report.fails else 0


if __name__ == "__main__":
    sys.exit(main())
