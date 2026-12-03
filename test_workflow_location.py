# -*- coding: utf-8 -*-
"""Workflow site-check.yml: живёт в .github/workflows, ходит на продакшн по
расписанию и обходится без секретов.

Пришёл на смену daily-parse (парсил ЦИАН с адресов GitHub — там пустоту,
прогон был красным всегда) и watchdog-db (следил за базой в git, а её там
нет) — 03.12.2026.
Запуск: python -m unittest test_workflow_location"""
import os
import unittest

import yaml

ROOT = os.path.dirname(os.path.abspath(__file__))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
WF = os.path.join(WORKFLOWS, "site-check.yml")


def doc():
    with open(WF, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


class TestWorkflowLocation(unittest.TestCase):
    def test_file_in_github_workflows(self):
        self.assertTrue(os.path.exists(WF), "workflow должен лежать в .github/workflows/")

    def test_valid_yaml_with_name(self):
        self.assertEqual(doc()["name"], "site-check")

    def test_dispatch_and_cron(self):
        triggers = doc()[True]  # ключ True: `on:` в yaml
        self.assertIn("workflow_dispatch", triggers)
        self.assertIn("cron", triggers["schedule"][0])


class TestSiteCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(WF, encoding="utf-8") as handle:
            cls.text = handle.read()

    def test_no_secrets_needed(self):
        # проверка наружная: только публичный https, никаких токенов
        self.assertNotIn("secrets.", self.text)

    def test_checks_liveness_db_search_and_app(self):
        for path in ("/health", "/healthz", "/api/search", "/app"):
            self.assertIn('"%s' % path, self.text, path)
        # свежесть базы и копия из утреннего прогона
        self.assertIn("fresh_min", self.text)
        self.assertIn("backup_age_h", self.text)
        # http-адрес должен приводить на https
        self.assertIn("http://techspendaudit.com", self.text)

    def test_red_run_on_failure(self):
        self.assertIn("sys.exit(1)", self.text)

    def test_dead_workflows_removed(self):
        # ежедневный красный шум в Actions: оба не могли стать зелёными
        for name in ("daily-parse.yml", "watchdog-db.yml"):
            self.assertFalse(os.path.exists(os.path.join(WORKFLOWS, name)), name)

    def test_diag_workflow_logs_in_with_key_not_password(self):
        # парольного входа на сервере нет, секрета VPS_PASSWORD — тоже
        with open(os.path.join(WORKFLOWS, "vps-diag.yml"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("secrets.VPS_SSH_KEY", text)
        self.assertNotIn("VPS_PASSWORD", text)
        self.assertNotIn("sshpass", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
