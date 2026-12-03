# -*- coding: utf-8 -*-
"""Фаза 7 (подготовка деплоя): локальная предполётная проверка и черновики.

Запуск: python -m unittest test_deploy_preflight -v
"""
import os
import shutil
import sys
import tempfile
import unittest
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "deploy"))

import preflight


class PreflightRepoCase(unittest.TestCase):
    """Предполётная проверка на текущем репозитории — зелёная целиком."""

    @classmethod
    def setUpClass(cls):
        cls.report = preflight.run(quick=False)

    def test_no_failures_in_repo(self):
        self.assertEqual(self.report.fails, 0)

    def test_expected_tables_created_by_ensure(self):
        import sqlite3
        import db_schema
        tmp = tempfile.mkdtemp(prefix="preflight_t_")
        try:
            conn = sqlite3.connect(os.path.join(tmp, "t.db"))
            db_schema.ensure(conn)
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            conn.close()
            self.assertTrue(set(preflight.EXPECTED_TABLES) <= tables)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class SecretsScannerCase(unittest.TestCase):
    def test_detects_realistic_bot_token(self):
        # Настоящий формат: id бота, двоеточие и ровно 35 символов. Строку
        # собираем на лету: в файле репозитория такой последовательности
        # быть не должно — иначе предполётная проверка честно поднимет тревогу.
        tail = "AAEqG4TzX7v" "Qw1Y2u3I4o5p6L7k8J9h0K1M"
        token = "1234567890:" + tail
        self.assertEqual(len(tail), 35)
        self.assertEqual(preflight.find_bot_tokens("токен = %s\n" % token), [token])

    def test_ignores_test_placeholders(self):
        for text in ("123456:TEST-NOT-A-REAL-TOKEN", "BOT_TOKEN=<ЗАПОЛНИТЬ>",
                     "111AAA:secretvalue", "8 (916) 123-45-67"):
            self.assertEqual(preflight.find_bot_tokens(text), [], text)


class WorkflowCase(unittest.TestCase):
    def test_required_excludes_present(self):
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("--delete", text)
        for item in preflight.REQUIRED_EXCLUDES:
            self.assertIn('--exclude "%s"' % item, text, item)

    def test_new_runtime_files_trigger_deploy(self):
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        for name in ("owner_classifier.py", "owner_rules.json", "mark_call.py",
                     "miniapp.py", "webapp.py", "lead_link.py", "jsonstore.py",
                     "sources/**"):
            self.assertIn('"%s"' % name, text, name)

    def test_deploy_logs_in_with_key_not_password(self):
        # Задача C (02.12.2026): вход по паролю падал на «Permission denied»;
        # деплой ходит на сервер только по ключу из секрета VPS_SSH_KEY.
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("secrets.VPS_SSH_KEY", text)
        self.assertNotIn("VPS_PASSWORD", text)
        self.assertNotIn("sshpass", text)

    def test_bootstrap_installs_webapp_and_restarts_services(self):
        # Задача C (02.12.2026): деплой ставит webapp и перезапускает оба
        # сервиса — иначе процесс продолжает выполнять старый код из памяти.
        with open(os.path.join(HERE, "deploy", "bootstrap-vps.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        for unit in ("realtor-runner", "realtor-webapp"):
            self.assertIn("cp deploy/%s.service /etc/systemd/system/%s.service"
                          % (unit, unit), text, unit)
            self.assertIn("systemctl restart %s" % unit, text, unit)
        self.assertIn("/health", text)
        self.assertNotIn("enable --now", text)
        # Ручной запуск без файла секретов их не трогает.
        self.assertIn("[ -f /tmp/realtor.env ]", text)

    def test_daily_parse_publishes_showcase_without_database(self):
        # Задача C (03.12.2026): база в git больше не хранится (Фаза 7), ветку
        # витрины нужно забирать явно (checkout знает только main — на этом
        # daily-parse падал с 28.11.2026), пустой разбор не публикуется.
        with open(os.path.join(HERE, ".github", "workflows", "daily-parse.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("git add -f listings.db", text)
        self.assertIn("git fetch origin gh-pages", text)
        self.assertLess(text.index("git fetch origin gh-pages"),
                        text.index("checkout -f -B gh-pages"))
        self.assertIn("exit 1", text)


class MorningCase(unittest.TestCase):
    def test_morning_backs_up_db_instead_of_git_push(self):
        # Задача C (03.12.2026): база в git больше не хранится — утренний прогон
        # делает датированную копию с restore-проверкой и чистит старые
        # (без ограничителя копии заполнят диск VPS).
        with open(os.path.join(HERE, "deploy", "morning.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("db_backup.py listings.db", text)
        self.assertIn("date +%F", text)
        self.assertNotIn("git_push_db", text)
        self.assertIn('-mtime +"$BACKUP_KEEP_DAYS" -delete', text)
        # Копия не зависит от Telegram: она делается раньше сводки (03.12.2026
        # сводка упала на недоступном api.telegram.org — копия не создалась).
        self.assertLess(text.index("db_backup.py listings.db"),
                        text.index("daily_digest.py\n"))


class DraftsCase(unittest.TestCase):
    def test_unit_and_nginx_drafts_exist(self):
        deploy = os.path.join(HERE, "deploy")
        for name in ("realtor-webapp.service", "nginx-realtor-webapp.conf.example"):
            self.assertTrue(os.path.exists(os.path.join(deploy, name)), name)
        with open(os.path.join(deploy, "realtor-webapp.service"),
                  encoding="utf-8") as handle:
            unit = handle.read()
        self.assertIn("webapp.py", unit)
        self.assertIn("/etc/realtor/env", unit)

    def test_domain_vhost_proxies_to_webapp(self):
        # Задача C (02.12.2026): сайт techspendaudit.com -> webapp на localhost;
        # HTTPS дописывает certbot, поэтому в репозитории только HTTP-часть.
        # Только главное имя: www мастер не использует (03.12.2026).
        with open(os.path.join(HERE, "deploy", "nginx-techspendaudit.com.conf"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("server_name techspendaudit.com;", text)
        self.assertNotIn("www.", text.split("server {")[1])
        self.assertIn("proxy_pass http://127.0.0.1:8000;", text)
        self.assertIn("acme-challenge", text)
        self.assertNotIn("listen 443", text)

    def test_morning_survives_unreachable_telegram(self):
        # 03.12.2026: сводка в Telegram падает на недоступном api.telegram.org
        # и не должна срывать публикацию витрины; сбой возвращается кодом выхода.
        with open(os.path.join(HERE, "deploy", "morning.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        digest = text.index("$PY daily_digest.py")
        vitrine = text.index("deploy/publish_vitrina.sh")
        final_exit = text.rindex('exit "$rc_digest"')
        self.assertLess(digest, vitrine)
        self.assertLess(vitrine, final_exit)


class CliCase(unittest.TestCase):
    def test_main_exit_code_and_output(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "deploy", "preflight.py"),
             "--quick", "--no-checklist"], cwd=HERE, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FAIL=0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
