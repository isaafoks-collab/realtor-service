# -*- coding: utf-8 -*-
"""Заявка собственника с контактом в боте (план B, G1): телефон кнопкой
Telegram или вручную, адрес, ссылка на объявление, отдельное согласие.
Заявки с телефонами видит только риэлтор. Запуск:
python -m unittest test_bot_leads
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-NOT-A-REAL-TOKEN")

import bot
import db_schema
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
    LISTINGS = (
        # url, город, комнаты, площадь, цена, verdict
        ("https://www.cian.ru/sale/flat/111/", "Одинцово", "2", 54.0, 6_500_000, 1),
        ("https://www.cian.ru/sale/flat/222/", "Одинцово", "2", 53.5, 7_000_000, -1),
        ("https://www.cian.ru/sale/flat/333/", "Москва", "2", 54.0, 12_000_000, 1),
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bot_leads_")
        self.db = os.path.join(self.tmp, "warm_leads.db")
        self.requests = os.path.join(self.tmp, "leads_requests.txt")
        self.saved = {name: getattr(warm_leads, name) for name in
                      ("DB_PATH", "LOG_PATH", "REQUEST_LOG_PATH", "MINIAPP_URL")}
        warm_leads.DB_PATH = self.db
        warm_leads.LOG_PATH = os.path.join(self.tmp, "leads_log.txt")
        warm_leads.REQUEST_LOG_PATH = self.requests
        warm_leads.MINIAPP_URL = "https://example.test/app"
        self.saved_bot = {name: getattr(bot, name) for name in
                          ("ROLE", "REALTOR_CHAT_ID", "state", "DB")}
        bot.REALTOR_CHAT_ID = None
        # своя база лотов: живая listings.db тестами не трогается
        bot.DB = os.path.join(self.tmp, "listings.db")
        listings = sqlite3.connect(bot.DB)
        db_schema.ensure(listings)
        for url, city, rooms, area, price, verdict in self.LISTINGS:
            listings.execute(
                "INSERT INTO listings (url, city, rooms, total_area, price, verdict, "
                "verdict_rules, address) VALUES (?,?,?,?,?,?,?,?)",
                (url, city, rooms, area, price, verdict, "x", "ул. Ленина, 5"))
        listings.commit()
        listings.close()
        self.sent = []
        self.orig_send = bot.bot.send_message
        self.orig_answer = bot.bot.answer_callback_query
        bot.bot.send_message = lambda chat_id, text, **kw: self.sent.append(
            (chat_id, text, kw.get("reply_markup")))
        self.answers = []
        bot.bot.answer_callback_query = lambda call_id, text=None, **kw: (
            self.answers.append(text))

    def tearDown(self):
        bot.bot.send_message = self.orig_send
        bot.bot.answer_callback_query = self.orig_answer
        for name, value in self.saved.items():
            setattr(warm_leads, name, value)
        for name, value in self.saved_bot.items():
            setattr(bot, name, value)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def say(self, text, user_id=OWNER):
        bot.flow(message(text, user_id))

    def last_text(self):
        return self.sent[-1][1]

    def all_text(self):
        return "\n".join(text for _, text, _ in self.sent)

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
        self.assertIn("Отлично, принёс заявку №1", self.all_text())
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
        self.assertIn("Отлично, принёс заявку №1", self.all_text())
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
        # без кода доступа вход закрыт и в боте, и в Mini App (кода «по
        # умолчанию» в исходниках больше нет); без chat id реалтору отказывает /лиды
        self.assertEqual(bot.validate_setup("realtor", {}), [
            "FREE_CODE не задан: вход по коду закрыт (бот и Mini App)",
            "REALTOR_CHAT_ID не задан: команда /лиды будет отказывать — "
            "отправьте боту /id и впишите chat id"])
        self.assertEqual(bot.validate_setup("realtor", {"FREE_CODE": "X"}), [
            "REALTOR_CHAT_ID не задан: команда /лиды будет отказывать — "
            "отправьте боту /id и впишите chat id"])
        self.assertEqual(bot.validate_setup(
            "realtor", {"FREE_CODE": "X", "REALTOR_CHAT_ID": "1"}), [])

    def test_code_entry_is_closed_without_free_code(self):
        old = bot.FREE_CODE
        bot.FREE_CODE = None
        try:
            bot.state.clear()
            self.say("🔑 Ввести код")
            self.assertEqual(self.last_text(), bot.CODE_DISABLED)
            self.assertEqual(bot.state[OWNER]["step"], "menu")
            # и командой код не принимается
            bot.access_cmd(message("/доступ PRYMO-2026"))
            self.assertEqual(self.last_text(), bot.CODE_DISABLED)
        finally:
            bot.FREE_CODE = old

    def test_id_command_answers_with_chat_id(self):
        # chat id нужен для REALTOR_CHAT_ID — иначе мастер его не узнает
        bot.id_cmd(message("/id", user_id=REALTOR))
        self.assertIn("Ваш chat id: %d" % REALTOR, self.last_text())
        self.assertIn("REALTOR_CHAT_ID", self.last_text())


class TokenByRoleCase(unittest.TestCase):
    """owners-бот берёт токен собственников, realtor-бот — свой: один файл
    секретов (/etc/realtor/env, токены.txt) кормит оба бота."""

    def role_token(self, role):
        env = dict(os.environ, PYTHONUTF8="1",
                   BOT_TOKEN="111111:TEST-NOT-A-REAL-TOKEN",
                   BOT_TOKEN_OWNERS="222222:TEST-NOT-A-REAL-TOKEN",
                   BOT_ROLE=role)
        env.pop("LISTINGS_DB", None)
        proc = subprocess.run(
            [sys.executable, "-c", "import bot; print(bot.ROLE, bot.TOKEN)"],
            cwd=os.path.dirname(os.path.abspath(__file__)), env=env,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        return proc.stdout.strip().splitlines()[-1]

    def test_each_role_takes_its_own_token(self):
        self.assertEqual(self.role_token("owners"), "owners 222222:TEST-NOT-A-REAL-TOKEN")
        self.assertEqual(self.role_token("realtor"), "realtor 111111:TEST-NOT-A-REAL-TOKEN")


def callback(data, user_id=OWNER):
    user = type("User", (), {"id": user_id})()
    return type("Call", (), {"data": data, "id": 42, "from_user": user,
                             "message": message(None, user_id)})()


class LinkCase(FlowCase):
    """G2: заявка связывается с лотом — по ссылке или кнопкой на кандидате."""

    def to_link_step(self):
        self.to_phone_step()
        bot.shared_contact(shared("+7 916 123-45-67"))

    def realtor_messages(self):
        # REALTOR_CHAT_ID приходит из окружения строкой
        return [text for chat, text, _ in self.sent if str(chat) == str(REALTOR)]

    def owner_texts(self):
        return [text for chat, text, _ in self.sent if chat == OWNER]

    def test_ref_link_puts_miniapp_card_into_realtor_card(self):
        bot.REALTOR_CHAT_ID = str(REALTOR)
        self.to_link_step()
        self.say("нет")
        self.say("https://www.cian.ru/sale/flat/111/?utm_source=tg")
        self.say(bot.CONSENT_BTN)
        self.assertIn("она связана с вашим объявлением", self.owner_texts()[-1])
        row = self.leads()[0]
        self.assertEqual((row["listing_id"], row["link_via"]),
                         ("https://www.cian.ru/sale/flat/111/", "ref"))
        cards = self.realtor_messages()
        self.assertEqual(len(cards), 1)
        self.assertIn("Карточка в Mini App: https://example.test/app?lot="
                      "https%3A%2F%2Fwww.cian.ru%2Fsale%2Fflat%2F111%2F", cards[0])

    def test_unknown_ref_offers_candidates_and_pick_links(self):
        bot.REALTOR_CHAT_ID = str(REALTOR)
        self.to_link_step()
        self.say("нет")
        self.say("https://www.cian.ru/sale/flat/999/")
        self.say(bot.CONSENT_BTN)
        chat, text, kb = self.sent[-1]
        self.assertEqual(chat, OWNER)
        self.assertIn("Нажмите кнопку под нужным номером", text)
        self.assertIn("1. 2-к · 54 м² · 6 500 000 ₽ · ул. Ленина, 5", text)
        self.assertIn("2. 2-к · 53.5 м² · 7 000 000 ₽ · ул. Ленина, 5", text)
        self.assertEqual([[b.text for b in row] for row in kb.keyboard],
                         [["Это моя квартира — 1"], ["Это моя квартира — 2"]])
        self.assertEqual([row[0].callback_data for row in kb.keyboard],
                         ["pick:1:1", "pick:1:2"])
        self.assertIsNone(self.leads()[0]["listing_id"])
        # заявка уже у риэлтора, подтверждения ещё нет
        self.assertEqual(len(self.realtor_messages()), 1)

        bot.picked_candidate(callback("pick:1:2"))
        self.assertEqual(self.answers[-1], "Готово")
        self.assertIn("заявка №1 связана с вашим объявлением", self.owner_texts()[-1])
        self.assertEqual(self.leads()[0]["listing_id"],
                         "https://www.cian.ru/sale/flat/222/")
        follow_ups = self.realtor_messages()[1:]
        self.assertEqual(len(follow_ups), 1)
        self.assertIn("Заявка №1: собственник подтвердил своё объявление.", follow_ups[0])
        self.assertIn("Карточка: https://example.test/app?lot=", follow_ups[0])
        self.assertIn("outcome=link_pick lead=1", read(self.requests))

    def test_stranger_cannot_link_and_stale_list_is_survivable(self):
        self.to_link_step()
        self.say("нет")
        self.say("нет")
        self.say(bot.CONSENT_BTN)
        bot.picked_candidate(callback("pick:1:1", user_id=REALTOR))
        self.assertEqual(self.answers[-1], "Список устарел")
        self.assertIsNone(self.leads()[0]["listing_id"])
        # чужая кнопка с чужим chat_id не должна цеплять чужую заявку
        self.assertFalse(warm_leads.link_lead(
            1, REALTOR, "https://www.cian.ru/sale/flat/111/", db_path=self.db))

    def test_no_candidates_no_offer(self):
        bot.state.clear()
        self.say(bot.HELP_BTN)
        for answer in ("Тула", "2", "54", "5/9", "нет", bot.DEADLINES[0]):
            self.say(answer)
        self.say(bot.PHONE_SKIP)
        self.say("нет")
        self.say("нет")
        self.assertIn("Отлично, принёс заявку №1", self.last_text())
        self.assertEqual(len(self.leads()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
