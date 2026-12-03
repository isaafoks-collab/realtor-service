# -*- coding: utf-8 -*-
"""Заявка собственника с контактом в боте (план B, G1): телефон кнопкой
Telegram или вручную, адрес, ссылка на объявление, отдельное согласие.
Заявки с телефонами видит только риэлтор. Запуск:
python -m unittest test_bot_leads
"""
import os
import shutil
import tempfile
import unittest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-NOT-A-REAL-TOKEN")

import bot
import warm_leads

OWNER = 501
REALTOR = 999


def message(text, user_id=OWNER, contact=None):
    chat = type("Chat", (), {"id": user_id})()
    user = type("User", (), {"id": user_id, "username": "owner"})()
    return type("Message", (), {"chat": chat, "text": text,
                                "from_user": user, "contact": contact})()


def shared(number):
    contact = type("Contact", (), {"phone_number": number})()
    return message(None, contact=contact)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class FlowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bot_leads_")
        self.db = os.path.join(self.tmp, "warm_leads.db")
        self.requests = os.path.join(self.tmp, "leads_requests.txt")
        self.saved = {name: getattr(warm_leads, name) for name in
                      ("DB_PATH", "LOG_PATH", "REQUEST_LOG_PATH")}
        warm_leads.DB_PATH = self.db
        warm_leads.LOG_PATH = os.path.join(self.tmp, "leads_log.txt")
        warm_leads.REQUEST_LOG_PATH = self.requests
        self.saved_bot = {name: getattr(bot, name) for name in
                          ("ROLE", "REALTOR_CHAT_ID", "state")}
        bot.REALTOR_CHAT_ID = None
        self.sent = []
        self.orig_send = bot.bot.send_message
        bot.bot.send_message = lambda chat_id, text, **kw: self.sent.append(
            (chat_id, text, kw.get("reply_markup")))

    def tearDown(self):
        bot.bot.send_message = self.orig_send
        for name, value in self.saved.items():
            setattr(warm_leads, name, value)
        for name, value in self.saved_bot.items():
            setattr(bot, name, value)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def say(self, text, user_id=OWNER):
        bot.flow(message(text, user_id))

    def last_text(self):
        return self.sent[-1][1]

    def leads(self):
        return warm_leads.list_leads(db_path=self.db)

    def to_phone_step(self):
        bot.state.clear()
        self.say(bot.HELP_BTN)
        for answer in ("Одинцово", "2", "54", "5/9", "7,2 млн", bot.DEADLINES[0]):
            self.say(answer)

    def test_phone_step_offers_contact_button(self):
        self.to_phone_step()
        self.assertEqual(self.last_text(), bot.PHONE_ASK)
        kb = self.sent[-1][2]
        self.assertEqual(kb.keyboard[0], [{"text": bot.PHONE_SHARE,
                                           "request_contact": True}])
        self.assertEqual([b["text"] for b in kb.keyboard[1]],
                         [bot.PHONE_TYPE, bot.PHONE_SKIP])

    def test_shared_phone_needs_consent_before_saving(self):
        self.to_phone_step()
        bot.shared_contact(shared("+7 916 123-45-67"))
        self.assertIn("Адрес квартиры?", self.last_text())
        self.say("ул. Ленина, 5, кв. 12")
        self.assertIn("Пришлите ссылку", self.last_text())
        self.say("https://www.cian.ru/sale/flat/111/")
        consent = self.last_text()
        self.assertIn("«Передаю номер +7 916 123-45-67 риэлтору „Прямо“ "
                      "для звонка по моему объекту»", consent)
        # до нажатия кнопки согласия ничего не сохранено
        self.assertEqual(self.leads(), [])
        self.say("не согласен")
        self.assertEqual(self.last_text(), consent)
        self.assertEqual(self.leads(), [])
        self.say(bot.CONSENT_BTN)
        self.assertIn("Отлично, принёс заявку №1", self.last_text())
        row = self.leads()[0]
        self.assertEqual(row[11:16], ("+79161234567", "telegram",
                                      row[13], "ул. Ленина, 5, кв. 12",
                                      "https://www.cian.ru/sale/flat/111/"))
        self.assertRegex(row[13], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+03:00$")

    def test_typed_phone_with_skips(self):
        self.to_phone_step()
        self.say(bot.PHONE_TYPE)
        self.say("не номер")
        self.assertIn("Не похоже на номер", self.last_text())
        self.say("8 (916) 123-45-67")
        self.assertIn("Адрес квартиры?", self.last_text())
        self.say("нет")
        self.assertIn("Пришлите ссылку", self.last_text())
        self.say("нет")
        self.assertIn("Подтвердите передачу номера", self.last_text())
        self.say(bot.CONSENT_BTN)
        row = self.leads()[0]
        self.assertEqual(row[11:14], ("+79161234567", "typed", row[13]))
        self.assertIsNone(row[14])
        self.assertIsNone(row[15])

    def test_edit_number_returns_to_phone_step(self):
        self.to_phone_step()
        bot.shared_contact(shared("+7 916 123-45-67"))
        self.say("нет")
        self.say("нет")
        self.say(bot.CONSENT_EDIT)
        self.assertEqual(self.last_text(), bot.PHONE_ASK)
        self.assertNotIn("h_phone", bot.state[OWNER])
        self.assertEqual(self.leads(), [])

    def test_skip_phone_saves_without_consent(self):
        self.to_phone_step()
        self.say(bot.PHONE_SKIP)
        self.say("нет")
        self.say("нет")
        self.assertIn("Отлично, принёс заявку №1", self.last_text())
        row = self.leads()[0]
        self.assertEqual(row[11:16], (None, None, None, None, None))

    def test_invalid_link_is_rejected(self):
        self.to_phone_step()
        self.say(bot.PHONE_SKIP)
        self.say("нет")
        self.say("моя квартира")
        self.assertIn("Нужна ссылка", self.last_text())
        self.assertEqual(bot.state[OWNER]["step"], "hlp_link")
        self.assertEqual(self.leads(), [])

    def test_leads_with_phones_only_for_realtor(self):
        warm_leads.save_lead(OWNER, {
            "city": "Одинцово", "deadline": "ближайшие 1–3 месяца",
            "contact_phone": "+79161234567", "contact_via": "telegram",
            "consent_at": "2026-12-03T06:30:00+03:00"}, db_path=self.db,
            request_log=self.requests)
        refusal = "Заявки доступны только риэлтору."

        bot.ROLE = "owners"
        bot.state.clear()
        bot.leads_cmd(message("/лиды"))
        self.assertEqual(self.sent[-1][1], refusal)

        bot.ROLE = "realtor"
        bot.REALTOR_CHAT_ID = str(REALTOR)
        bot.leads_cmd(message("/лиды"))
        self.assertEqual(self.sent[-1][1], refusal)
        bot.state.clear()
        self.say("✅ Обработать №1")
        self.assertEqual(self.sent[-1][1], refusal)
        self.assertEqual(len(self.leads()), 1)

        bot.state.clear()
        bot.leads_cmd(message("/лиды", user_id=REALTOR))
        self.assertIn("Телефон: +7 916 123-45-67 — передал сам (кнопкой Telegram)",
                      self.sent[-2][1])
        log = read(self.requests)
        self.assertIn("user=%d outcome=view lead=1" % REALTOR, log)
        self.say("✅ Обработать №1", user_id=REALTOR)
        self.assertEqual(self.leads(), [])

    def test_validate_setup_names_missing_pieces(self):
        self.assertEqual(bot.validate_setup("owners", {"FREE_CODE": "X"}),
                         ["REALTOR_CHAT_ID не задан: заявки собственников "
                          "останутся только в логе, риэлтор их не увидит"])
        self.assertEqual(bot.validate_setup(
            "owners", {"FREE_CODE": "X", "REALTOR_CHAT_ID": "1"}), [])
        self.assertEqual(bot.validate_setup("realtor", {}),
                         ["FREE_CODE не задан: действует код доступа из исходников"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
