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
                     "redact.py", "runlog.py", "db_backup.py", "sources/**"):
            self.assertIn('"%s"' % name, text, name)

    def test_env_file_step_carries_free_code(self):
        # 03.12.2026: код доступа — секрет GitHub, деплой пишет его на сервере
        # в /etc/realtor/env (600); пустой секрет = вход по коду закрыт
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("FREE_CODE: ${{ secrets.FREE_CODE }}", text)
        self.assertIn("FREE_CODE=$FREE_CODE\n", text)
        self.assertIn("chmod 600 /tmp/realtor.env", text)

    def test_deploy_logs_in_with_key_not_password(self):
        # Задача C (02.12.2026): вход по паролю падал на «Permission denied»;
        # деплой ходит на сервер только по ключу из секрета VPS_SSH_KEY.
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("secrets.VPS_SSH_KEY", text)
        self.assertNotIn("VPS_PASSWORD", text)
        self.assertNotIn("sshpass", text)

    def test_copy_step_does_not_update_apt(self):
        # 23.12.2026: rsync в образе ubuntu-latest уже есть — обновлять списки
        # apt перед копированием на каждом деплое не нужно
        with open(os.path.join(HERE, ".github", "workflows", "deploy-vps.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("apt-get update", text)
        self.assertIn("command -v rsync >/dev/null || sudo apt-get install",
                      text)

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

    def test_bootstrap_journal_tails_are_bounded(self):
        # 16.12.2026: на VPS журнал ~700 МБ на медленном диске — два «хвоста
        # журнала» в конце деплоя читались 12 минут (из 27). Чтение — по
        # индексу юнита и с пределом времени: не успел — деплой идёт дальше.
        with open(os.path.join(HERE, "deploy", "bootstrap-vps.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        reads = [line for line in text.splitlines() if "journalctl" in line]
        self.assertEqual(len(reads), 2)
        for line in reads:
            self.assertIn("timeout ", line)
            self.assertIn("_SYSTEMD_UNIT=", line)
            self.assertNotIn(" -u ", line)

    def test_bootstrap_touches_apt_only_on_a_fresh_server(self):
        # 23.12.2026: apt-get update на каждом деплое не нужен — venv уже стоит;
        # на новом сервере (venv нет) списки обновляются и ставится python3-venv,
        # а ошибка больше не глотается («|| true» оставлял сервер без venv)
        with open(os.path.join(HERE, "deploy", "bootstrap-vps.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        guard = text.index("if [ ! -x venv/bin/python ]; then")
        update = text.index("apt-get update")
        install = text.index("apt-get install -y -qq python3-venv")
        self.assertLess(guard, update)
        self.assertLess(update, install)
        self.assertIn("python3-venv\nfi\npython3 -m venv venv", text)
        self.assertNotIn("|| true\npython3 -m venv", text)
        self.assertEqual(text.count("apt-get update"), 1)

    def test_bootstrap_installs_server_limits(self):
        # блок «Диск» (17.12.2026): журнал systemd ≤ 50 МБ, sysctl, logrotate.
        # Файлы — в репозитории; на сервер ставятся из деплоя, только когда
        # отличаются от установленных.
        deploy = os.path.join(HERE, "deploy")
        with open(os.path.join(deploy, "bootstrap-vps.sh"), encoding="utf-8") \
                as handle:
            self.assertIn("bash deploy/limits/install.sh", handle.read())
        with open(os.path.join(deploy, "limits", "journald-50-size.conf"),
                  encoding="utf-8") as handle:
            self.assertIn("SystemMaxUse=50M", handle.read())
        with open(os.path.join(deploy, "limits", "sysctl-90-realtor.conf"),
                  encoding="utf-8") as handle:
            sysctl = handle.read()
        for line in ("vm.swappiness = 10", "vm.dirty_background_bytes = 8388608",
                     "vm.dirty_bytes = 33554432"):
            self.assertIn(line, sysctl)
        with open(os.path.join(deploy, "limits", "logrotate-realtor-service"),
                  encoding="utf-8") as handle:
            rotate = handle.read()
        for line in ("size 10M", "rotate 3", "compress",
                     "/opt/realtor-service/*.log"):
            self.assertIn(line, rotate)
        with open(os.path.join(deploy, "limits", "install.sh"),
                  encoding="utf-8") as handle:
            install = handle.read()
        # идемпотентность: менять сервер только при отличии файла
        self.assertIn('sudo cmp -s "$1" "$2"', install)
        self.assertIn('sudo install -D -m 644 "$1" "$2"', install)
        self.assertIn("systemctl restart systemd-journald", install)
        for target in ("/etc/systemd/journald.conf.d/50-size.conf",
                       "/etc/sysctl.d/90-realtor.conf",
                       "/etc/logrotate.d/realtor-service"):
            self.assertIn(target, install)

    def test_site_check_replaces_dead_workflows(self):
        # 03.12.2026: daily-parse (ЦИАН с адресов GitHub отдаёт пустоту) и
        # watchdog-db (следил за базой в git, а её там нет) краснели всегда.
        # Вместо них — наружная проверка продакшена без секретов.
        workflows = os.path.join(HERE, ".github", "workflows")
        with open(os.path.join(workflows, "site-check.yml"),
                  encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("secrets.", text)
        for path in ("/health", "/healthz", "/api/search", "/app"):
            self.assertIn('"%s' % path, text, path)
        for name in ("daily-parse.yml", "watchdog-db.yml"):
            self.assertFalse(os.path.exists(os.path.join(workflows, name)), name)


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

    def test_morning_parse_yields_to_running_runner(self):
        # 10.12.2026: сбор идёт круглосуточно в realtor-runner, а утренний прогон
        # собирал второй раз — оба писали один буфер data/listings.json, файл
        # оказывался нечитаемым, и прогон падал до копии базы. Пока конвейер
        # работает, разбор в прогоне пропущен; без конвейера — как прежде.
        with open(os.path.join(HERE, "deploy", "morning.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        guard = text.index("if systemctl is-active --quiet realtor-runner")
        parse = text.index("$PY orchestrator.py parse")
        backup = text.index("db_backup.py listings.db")
        self.assertLess(guard, parse)
        self.assertLess(parse, backup)
        self.assertIn("шаг пропущен", text[guard:parse])
        self.assertIn("then", text[guard:parse].splitlines()[0])

    def test_morning_runs_alone_under_flock_and_checks_disk(self):
        # 23.12.2026: таймер и ручной запуск не работают одновременно (замок
        # flock; занятый — уходит молча, это не сбой). Диск — та же проверка,
        # что у конвейера раз в час: с порога alerts.DISK_THRESHOLD_PCT — в ленту.
        with open(os.path.join(HERE, "deploy", "morning.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        opened = text.index("exec 9>/opt/realtor-service/data/.morning.lock")
        locked = text.index("flock -n 9")
        self.assertLess(opened, locked)
        self.assertLess(locked, text.index("db_backup.py listings.db"))
        self.assertLess(locked, text.index("$PY orchestrator.py parse"))
        busy = text[locked:text.index("fi", locked)]
        self.assertIn("exit 0", busy)
        self.assertIn("предыдущий прогон ещё идёт", busy)
        self.assertIn("alerts.check_disk()", text)
        self.assertNotIn("send_fail", busy)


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

    def test_morning_survives_digest_failure_and_has_no_telegram(self):
        # 03.12.2026: сводка падала на недоступном api.telegram.org и не должна
        # была ронять ни публикацию витрины, ни сам прогон. С 09.12.2026
        # сводка пишется на сайт (/digest), Telegram нет нигде: разбор и копия
        # сделаны — юнит зелёный, в журнале строка-предупреждение, причина — в
        # ленте тревог (alerts.py).
        with open(os.path.join(HERE, "deploy", "morning.sh"),
                  encoding="utf-8") as handle:
            text = handle.read()
        digest = text.index("$PY daily_digest.py")
        warning = text.index("ПРЕДУПРЕЖДЕНИЕ — сводка не записалась")
        vitrine = text.index("deploy/publish_vitrina.sh")
        self.assertLess(digest, warning)
        self.assertLess(warning, vitrine)
        self.assertNotIn('exit "$rc_digest"', text)
        self.assertIn("прогон завершён с предупреждением", text)
        # тревога о сбое прогона — в ленту сайта, не в мессенджер
        self.assertIn("alerts.add(", text)
        for gone in ("send_fallback", "BOT_TOKEN", "CHAT_ID",
                     "api.telegram.org"):
            self.assertNotIn(gone, text)

    def test_owners_bot_unit_is_ready_but_not_installed(self):
        # С VPS api.telegram.org недоступен (03.12.2026): бот собственников
        # работает на ноутбуке. Unit лежит в репозитории, деплой его не ставит.
        deploy = os.path.join(HERE, "deploy")
        with open(os.path.join(deploy, "realtor-owners.service"),
                  encoding="utf-8") as handle:
            unit = handle.read()
        self.assertIn("Environment=BOT_ROLE=owners", unit)
        self.assertIn("/etc/realtor/env", unit)
        with open(os.path.join(deploy, "bootstrap-vps.sh"),
                  encoding="utf-8") as handle:
            bootstrap = handle.read()
        self.assertNotIn("realtor-owners", bootstrap)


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
