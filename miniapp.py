# -*- coding: utf-8 -*-
"""Mini App «Прямо» для риэлтора: подборка собственников и «Первый звонок».

Живёт в том же процессе, что и поиск (webapp.py), на том же порту — без
привязки к хостингу: /app открывается и в обычном браузере, и в Telegram.

    python webapp.py --db listings.db --port 8000   →  http://127.0.0.1:8000/app

Маршруты (HTTP-обвязку делает webapp.Handler, здесь — логика):
    GET  /app                  страница приложения
    POST /api/app/session      вход: код доступа или Telegram initData
    POST /api/app/logout       выйти
    GET  /api/app/me           кто вошёл
    GET  /api/app/lots        подборка — только verdict=1 (OWNER_SQL);
                             contact=1 — только лоты с собственником на связи,
                             lot=<url> — один лот (ссылка из карточки заявки)
    POST /api/app/call        «Первый звонок» начат
    POST /api/app/call_result итог звонка: owner | agent | no_answer
    POST /api/app/contact     телефон собственника из заявки
    GET  /api/app/stats       счётчики звонков

Доступ. Код тот же, что в боте (access.py, FREE_CODE). В браузере верный код
открывает сессию в памяти сервера (живёт до перезапуска или 30 дней). В
Telegram пользователя опознаёт подпись initData; если вечного доступа у него
нет — вводит код, и доступ выдаётся как в боте (таблица granted).

«Первый звонок». Итог «агент» сразу вызывает mark_call: лот получает
verdict=2 и исчезает из подборки у всех, инцидент пишется в source_health.
Итоги лежат в call_log (listings.db): по ним считается, сколько собственников
подтверждено звонком, — цифра для отчёта «X из Y проверены звонком».

Контакт собственника (план B, G3). Собственник оставляет заявку с телефоном
в owners-боте и привязывает её к лоту (lead_link). Такой лот идёт в подборке
первым, с пометкой «собственник на связи». Номер отдаёт только
POST /api/app/contact по сессии — в подборке его нет, открытые / и
/api/search о нём не знают. Каждое раскрытие пишется в contact_view_log
(кто, когда, какая заявка). Итог звонка меняет статус заявки; «агент»
выключает контакт. Доступ к контакту — всем вошедшим (решение мастера
02.12.2026). База заявок — warm_leads.db рядом с listings.db.
"""
import datetime
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from http.cookies import SimpleCookie
from urllib.parse import parse_qsl

import access
import db_schema
import lead_link
import mark_call
import warm_leads
from owner_classifier import OWNER_SQL

COOKIE = "prymo_session"
SESSION_TTL = 30 * 24 * 3600          # секунд
INIT_DATA_TTL = 24 * 3600            # подпись Telegram старше суток не принимаем
RESULTS = ("owner", "agent", "no_answer")
RESULT_LABELS = {"owner": "Собственник", "agent": "Агент",
                 "no_answer": "Не дозвонился"}
MAX_FAILS = 10                       # неверных кодов с адреса за FAIL_WINDOW
FAIL_WINDOW = 600


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def verify_init_data(init_data, bot_token, now=None, max_age=INIT_DATA_TTL):
    """Подпись Telegram WebApp initData -> (ok, данные или причина).

    Схема из документации Telegram: secret_key = HMAC_SHA256(key="WebAppData",
    msg=bot_token); sign = HMAC_SHA256(secret_key, data_check_string), где
    data_check_string — пары «key=value» без hash, по алфавиту ключей.
    """
    if not init_data or not bot_token:
        return False, "no_init_data"
    pairs = parse_qsl(init_data, keep_blank_values=True)
    fields = dict(pairs)
    sent = fields.get("hash")
    if not sent:
        return False, "no_hash"
    data_check_string = "\n".join(
        "%s=%s" % item for item in sorted((k, v) for k, v in pairs if k != "hash"))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, sent):
        return False, "bad_hash"
    moment = now if now is not None else time.time()
    try:
        auth_date = int(fields.get("auth_date") or 0)
    except ValueError:
        auth_date = 0
    if auth_date <= 0 or moment - auth_date > max_age:
        return False, "stale"
    try:
        user = json.loads(fields.get("user") or "{}")
    except ValueError:
        user = {}
    if not isinstance(user, dict) or not user.get("id"):
        return False, "no_user"
    return True, {"user": user, "auth_date": auth_date}


class App:
    """Состояние Mini App: сессии, код доступа, токен бота, база."""

    def __init__(self, db_path, free_code=None, bot_token=None, clock=time.time,
                 leads_db_path=None):
        self.db_path = db_path
        # Заявки собственников лежат рядом с базой лотов (на сервере и на
        # ноутбуке — один каталог).
        self.leads_db_path = leads_db_path if leads_db_path is not None \
            else os.path.join(os.path.dirname(os.path.abspath(db_path)),
                              "warm_leads.db")
        self.free_code = free_code if free_code is not None \
            else access.free_code()
        self.bot_token = bot_token if bot_token is not None \
            else os.getenv("BOT_TOKEN", "")
        self.clock = clock
        self.sessions = {}            # token -> сессия
        self.fails = {}               # ip -> [время неверных попыток]
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            db_schema.ensure(conn)
        finally:
            conn.close()

    # --- сессии -------------------------------------------------------------
    def _issue(self, session):
        token = secrets.token_urlsafe(32)
        session["expires"] = self.clock() + SESSION_TTL
        self.sessions[token] = session
        return token, session

    def session_from_cookie(self, cookie_header):
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header or "")
        except Exception:  # noqa: BLE001 - чужой Cookie не должен ронять запрос
            return None
        morsel = cookie.get(COOKIE)
        if not morsel:
            return None
        session = self.sessions.get(morsel.value)
        if not session:
            return None
        if session["expires"] < self.clock():
            self.sessions.pop(morsel.value, None)
            return None
        return session

    def cookie_header(self, token, drop=False):
        if drop:
            return ("%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
                    % COOKIE)
        return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (
            COOKIE, token, SESSION_TTL)

    def _blocked(self, ip):
        recent = [t for t in self.fails.get(ip, []) if self.clock() - t < FAIL_WINDOW]
        self.fails[ip] = recent
        return len(recent) >= MAX_FAILS

    def _code_ok(self, code):
        return bool(self.free_code) and bool(code) and \
            code.strip().upper() == self.free_code.strip().upper()

    def login(self, payload, ip):
        """Вход -> (статус, тело, cookie|None)."""
        if self._blocked(ip):
            return 429, {"error": "много неверных кодов, подождите 10 минут"}, None
        if not self.free_code:
            # Кода «по умолчанию» нет: пока FREE_CODE не задан, вход по коду закрыт.
            return 403, {"error": "ввод кода отключён: код доступа не задан",
                         "code_disabled": True}, None
        init_data = str(payload.get("initData") or "")
        code = str(payload.get("code") or "")
        if init_data:
            ok, data = verify_init_data(init_data, self.bot_token, self.clock())
            if not ok:
                return 403, {"error": "подпись Telegram не сошлась: %s" % data}, None
            user = data["user"]
            user_id = int(user["id"])
            if access.has_access(user_id):
                token, session = self._issue({
                    "user_id": str(user_id), "telegram": True,
                    "name": " ".join(filter(None, (user.get("first_name"),
                                                   user.get("last_name"))))})
                return 200, {"ok": True, "session": self._public(session)}, \
                    self.cookie_header(token)
            if not code:
                # Кода не вводили — это не неверная попытка, а первый вход.
                return 403, {"error": "нужен код доступа", "need_code": True,
                             "user": {"id": user_id}}, None
            if not self._code_ok(code):
                self.fails.setdefault(ip, []).append(self.clock())
                return 403, {"error": "код не подошёл", "need_code": True,
                             "user": {"id": user_id}}, None
            access.grant(user_id, code, self.free_code)
            token, session = self._issue({
                "user_id": str(user_id), "telegram": True,
                "name": " ".join(filter(None, (user.get("first_name"),
                                               user.get("last_name"))))})
            return 200, {"ok": True, "session": self._public(session),
                         "granted": True}, self.cookie_header(token)
        if not self._code_ok(code):
            self.fails.setdefault(ip, []).append(self.clock())
            return 403, {"error": "код не подошёл"}, None
        token, session = self._issue({
            "user_id": "web-" + secrets.token_hex(6), "telegram": False,
            "name": ""})
        return 200, {"ok": True, "session": self._public(session)}, \
            self.cookie_header(token)

    @staticmethod
    def _public(session):
        return {"user_id": session["user_id"], "telegram": session["telegram"],
                "name": session["name"]}

    # --- данные -------------------------------------------------------------
    def _search(self, **kwargs):
        # Поздний импорт: webapp подключает этот модуль для маршрутов /app.
        import webapp
        return webapp.search(self.db_path, **kwargs)

    def cities(self):
        """Города, где есть что показать (только verdict=1 с ценой)."""
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            return [row[0] for row in conn.execute(
                "SELECT DISTINCT city FROM listings WHERE city IS NOT NULL "
                "AND city != '' AND price IS NOT NULL AND %s ORDER BY city"
                % OWNER_SQL)]
        finally:
            conn.close()

    def lots(self, session, query):
        params = {key: values[0] for key, values in query.items()}
        rooms = params.get("rooms") or None
        if rooms and rooms != "studio" and not rooms.isdigit():
            return 400, {"error": "rooms: ожидается число или studio"}
        try:
            limit = int(params.get("limit") or 20)
        except ValueError:
            limit = 20
        # Контакт собственника (G3): лоты с заявкой на связи идут первыми,
        # contact=1 оставляет только их, lot — открыть один лот по ссылке
        # из карточки заявки. Самого номера в подборке нет.
        linked = lead_link.linked_leads(self.leads_db_path)
        contact_urls = self._visible_contacts(linked)
        only = None
        if params.get("lot"):
            only = [params["lot"]]
        elif params.get("contact") == "1":
            only = contact_urls
        result = self._search(city=params.get("city") or None, rooms=rooms,
                              sort=params.get("sort") or "price_asc", limit=limit,
                              only_urls=only, first_urls=contact_urls,
                              also_urls=contact_urls)
        on_line = set(contact_urls)
        calls = self._my_calls(session["user_id"])
        for item in result["items"]:
            item["call"] = calls.get(item["url"])
            item["contact"] = {
                "available": item["url"] in on_line,
                "lead_id": linked[item["url"]]["lead_id"]
                if item["url"] in on_line else None}
        result["contact_total"] = len(contact_urls)
        result["stats"] = self.stats(session)
        result["cities"] = self.cities()
        return 200, result

    def _visible_contacts(self, linked):
        """Лоты с заявкой на связи, которые вообще показываются в подборке:
        есть цена и verdict разрешает контакт (решение мастера)."""
        if not linked:
            return []
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            marks = ",".join("?" * len(linked))
            rows = conn.execute(
                "SELECT url, verdict FROM listings "
                "WHERE price IS NOT NULL AND url IN (%s)" % marks,
                list(linked)).fetchall()
        finally:
            conn.close()
        return [url for url, verdict in rows
                if lead_link.contact_allowed(verdict, linked[url])]

    def _lot_state(self, conn, url):
        """(показан ли лот в подборке, заявка на связи | None). Показан —
        verdict=1 либо «не знаем» с заявкой собственника на связи."""
        row = conn.execute("SELECT verdict FROM listings WHERE url=?",
                           (url,)).fetchone()
        if not row:
            return False, None
        lead = lead_link.on_connection(self.leads_db_path, [url]).get(url)
        return (row[0] == 1 or lead_link.contact_allowed(row[0], lead)), lead

    def contact(self, session, payload):
        """Телефон собственника из заявки — только по сессии и только для
        лота с заявкой на связи. Каждое раскрытие — в contact_view_log."""
        url = str(payload.get("url") or "")
        if not url:
            return 400, {"error": "нужен url лота"}
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            shown, lead = self._lot_state(conn, url)
            if not shown or not lead:
                return 404, {"error": "контакта собственника нет"}
            conn.execute(
                "INSERT INTO contact_view_log "
                "(listing_id, lead_id, user_id, viewed_at) VALUES (?,?,?,?)",
                (url, lead["lead_id"], session["user_id"], now_iso()))
            conn.commit()
        finally:
            conn.close()
        return 200, {"ok": True, "phone": lead["phone"],
                     "phone_label": warm_leads.format_phone(lead["phone"]),
                     "lead_id": lead["lead_id"]}

    def _lead_status(self, url, result):
        """Итог звонка меняет статус заявки собственника (G3). Подтверждённый
        «собственник» не сменится позже на «не дозвонился»; «агент» выключает
        контакт (потом заявка уже не находится — on_connection её не отдаёт).
        -> новый статус | None."""
        lead = lead_link.on_connection(self.leads_db_path, [url]).get(url)
        if not lead:
            return None
        status = {"owner": "owner", "no_answer": "no_answer",
                  "agent": "agent"}[result]
        if lead["status"] == "owner" and status == "no_answer":
            return None
        if not warm_leads.set_status(lead["lead_id"], status,
                                     db_path=self.leads_db_path):
            return None
        return status

    def _my_calls(self, user_id):
        """Последний итог звонка по лоту для этого пользователя."""
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            rows = conn.execute(
                "SELECT listing_id, result FROM call_log WHERE user_id=? "
                "ORDER BY id", (user_id,)).fetchall()
        finally:
            conn.close()
        return {url: result for url, result in rows}

    def stats(self, session):
        """Сколько лотов проверено звонком и с каким итогом."""
        calls = self._my_calls(session["user_id"])
        done = [result for result in calls.values() if result in RESULTS]
        return {
            "calls": len(calls),
            "owner": done.count("owner"),
            "agent": done.count("agent"),
            "no_answer": done.count("no_answer"),
            "open": sum(1 for result in calls.values() if not result),
        }

    def start_call(self, session, payload):
        url = str(payload.get("url") or "")
        if not url:
            return 400, {"error": "нужен url лота"}
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            shown, _ = self._lot_state(conn, url)
            if not shown:
                return 404, {"error": "лот не найден в выдаче"}
            conn.execute(
                "INSERT INTO call_log (listing_id, user_id, called_at) "
                "VALUES (?,?,?)", (url, session["user_id"], now_iso()))
            conn.commit()
        finally:
            conn.close()
        return 200, {"ok": True}

    def call_result(self, session, payload):
        url = str(payload.get("url") or "")
        result = str(payload.get("result") or "")
        note = str(payload.get("note") or "")[:200]
        if result not in RESULTS:
            return 400, {"error": "result: %s" % " | ".join(RESULTS)}
        if not url:
            return 400, {"error": "нужен url лота"}
        marked = None
        if result == "agent":
            conn = sqlite3.connect(self.db_path, timeout=30)
            try:
                outcome = mark_call.mark_call(
                    conn, url, "agent",
                    note=note or "Первый звонок: ответил агент",
                    apply=True)
                marked = {"changed": outcome["changed"],
                          "verdict": outcome["after"]["verdict"] if outcome["after"] else None}
            finally:
                conn.close()
            if not outcome["found"]:
                return 404, {"error": "лот не найден"}
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            stamp = now_iso()
            row = conn.execute(
                "SELECT id FROM call_log WHERE user_id=? AND listing_id=? "
                "AND result IS NULL ORDER BY id DESC LIMIT 1",
                (session["user_id"], url)).fetchone()
            if row:
                conn.execute("UPDATE call_log SET result=?, result_at=?, note=? "
                             "WHERE id=?", (result, stamp, note, row[0]))
            else:
                conn.execute(
                    "INSERT INTO call_log (listing_id, user_id, called_at, "
                    "result, result_at, note) VALUES (?,?,?,?,?,?)",
                    (url, session["user_id"], stamp, result, stamp, note))
            conn.commit()
        finally:
            conn.close()
        body = {"ok": True, "result": result, "stats": self.stats(session)}
        lead_status = self._lead_status(url, result)
        if lead_status:
            body["lead_status"] = lead_status
        if marked:
            body["marked"] = marked
        return 200, body

    # --- диспетчер ----------------------------------------------------------
    def handle_get(self, action, query, cookie_header):
        session = self.session_from_cookie(cookie_header)
        if action == "me":
            return 200, {"ok": bool(session),
                         "session": self._public(session) if session else None}
        if not session:
            return 401, {"error": "нужен вход"}
        if action == "lots":
            return self.lots(session, query)
        if action == "stats":
            return 200, self.stats(session)
        return 404, {"error": "не найдено"}

    def handle_post(self, action, payload, cookie_header, ip):
        """-> (статус, тело, cookie | None)."""
        if action == "session":
            return self.login(payload, ip)
        if action == "logout":
            session = self.session_from_cookie(cookie_header)
            for token, item in list(self.sessions.items()):
                if item is session:
                    self.sessions.pop(token, None)
            return 200, {"ok": True}, self.cookie_header("", drop=True)
        status, body = self._post_as_session(action, payload, cookie_header)
        return status, body, None

    def _post_as_session(self, action, payload, cookie_header):
        session = self.session_from_cookie(cookie_header)
        if not session:
            return 401, {"error": "нужен вход"}
        if action == "call":
            return self.start_call(session, payload)
        if action == "call_result":
            return self.call_result(session, payload)
        if action == "contact":
            return self.contact(session, payload)
        return 404, {"error": "не найдено"}


PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Прямо — собственники</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root { --bg:#f4f6f8; --card:#fff; --text:#1a1a1a; --muted:#5b6470; --line:#dfe3e8;
          --accent:#0b57d0; --ok:#067647; --bad:#b42318; --warn:#8a4b00; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#121212; --card:#1c1f24; --text:#e6e6e6; --muted:#9aa4b2;
            --line:#2c3138; --accent:#7fb0ff; --ok:#69db7c; --bad:#ff8a80; --warn:#ffc078; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:16px/1.45 system-ui,
         -apple-system, "Segoe UI", Roboto, sans-serif; padding-bottom: 3rem; }
  header { position:sticky; top:0; z-index:2; background:var(--card);
           border-bottom:1px solid var(--line); padding:.6rem .9rem; }
  h1 { font-size:1.15rem; margin:0; }
  .stats { color:var(--muted); font-size:.9rem; margin-top:.15rem; }
  .filters { display:flex; flex-wrap:wrap; gap:.5rem; padding:.7rem .9rem 0; }
  select, input, button { font:inherit; padding:.55rem .7rem; border-radius:10px;
                          border:1px solid var(--line); background:var(--card);
                          color:var(--text); min-height:44px; }
  select { flex:1 1 7rem; }
  button { background:var(--accent); color:#fff; border-color:var(--accent);
           font-weight:600; cursor:pointer; flex:1 1 8rem; }
  button.ghost { background:var(--card); color:var(--text); border-color:var(--line); }
  button.ok { background:var(--ok); border-color:var(--ok); }
  button.bad { background:var(--bad); border-color:var(--bad); }
  main { padding:.7rem .9rem; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px;
          padding:.85rem .95rem; margin-bottom:.7rem; }
  .price { font-size:1.3rem; font-weight:700; color:var(--accent); }
  .row { margin:.2rem 0; }
  .muted { color:var(--muted); font-size:.92rem; }
  .badge { display:inline-block; padding:.05rem .55rem; border-radius:999px;
           font-size:.8rem; font-weight:600; margin-right:.3rem;
           background:color-mix(in srgb, var(--ok) 16%, transparent); color:var(--ok); }
  .badge.bad { background:color-mix(in srgb, var(--bad) 16%, transparent); color:var(--bad); }
  .badge.warn { background:color-mix(in srgb, var(--warn) 18%, transparent); color:var(--warn); }
  .badge.line { background:color-mix(in srgb, var(--accent) 16%, transparent); color:var(--accent); }
  .contact { margin-top:.5rem; }
  .contact button, .contact a { width:100%; text-align:center; text-decoration:none; }
  .phone { font-size:1.1rem; font-weight:700; letter-spacing:.02em; }
  .actions { display:flex; flex-wrap:wrap; gap:.5rem; margin-top:.6rem; }
  .actions a { flex:1 1 8rem; text-align:center; text-decoration:none; }
  .result { display:none; margin-top:.6rem; padding-top:.6rem; border-top:1px dashed var(--line); }
  .result.show { display:block; }
  .result p { margin:0 0 .4rem; font-size:.92rem; color:var(--muted); }
  .result button { min-height:40px; font-size:.95rem; }
  .card.gone { opacity:.45; }
  .empty { color:var(--muted); padding:1.2rem .9rem; text-align:center; }
  #login { position:fixed; inset:0; background:var(--bg); z-index:5; display:flex;
           flex-direction:column; justify-content:center; padding:1.2rem; }
  #login[hidden] { display:none; }
  #login label { color:var(--muted); margin-bottom:.4rem; }
  #login .row { display:flex; gap:.5rem; }
  #login input { flex:1; }
  #login .err { color:var(--bad); min-height:1.4rem; margin-top:.5rem; }
  a { color:var(--accent); }
</style>
</head>
<body>
<div id="login" hidden>
  <label for="code">Код доступа — его выдают по приглашению</label>
  <div class="row"><input id="code" autocomplete="off" placeholder="PRYMO-XXXX"
      inputmode="text"> <button id="enter">Войти</button></div>
  <div class="err" id="login-err"></div>
</div>
<header>
  <h1>Прямо — квартиры от собственников</h1>
  <div class="stats" id="stats">…</div>
</header>
<div class="filters">
  <select id="city"></select>
  <select id="rooms">
    <option value="">Любые комнаты</option><option value="studio">Студия</option>
    <option value="1">1</option><option value="2">2</option><option value="3">3</option>
  </select>
  <select id="sort">
    <option value="price_asc">Дешевле сначала</option>
    <option value="price_desc">Дороже сначала</option>
  </select>
  <select id="contact">
    <option value="">Все лоты</option>
    <option value="1">Собственник на связи</option>
  </select>
</div>
<main id="list"></main>

<script>
(function () {
  var list = document.getElementById('list'), stats = document.getElementById('stats');
  var login = document.getElementById('login'), codeInput = document.getElementById('code');
  var initData = null;
  // lot — ссылка из карточки заявки: открыть один лот; сбрасывается, как
  // только риэлтор меняет любой фильтр
  var lot = new URLSearchParams(location.search).get('lot');
  try { if (window.Telegram && window.Telegram.WebApp) {
    window.Telegram.WebApp.ready(); window.Telegram.WebApp.expand();
    initData = window.Telegram.WebApp.initData || null; } } catch (e) {}

  function esc(value) { return String(value == null ? '' : value).replace(/[&<>"']/g,
    function (ch) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]; }); }
  function post(action, body) {
    return fetch('/api/app/' + action, { method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {}) })
      .then(function (response) { return response.json().then(function (data) {
        data._status = response.status; return data; }); });
  }
  function get(action, query) {
    return fetch('/api/app/' + action + (query || ''), { credentials: 'same-origin',
      cache: 'no-store' })
      .then(function (response) { return response.json().then(function (data) {
        data._status = response.status; return data; }); });
  }
  function money(value) { return value == null ? '—' :
    Number(value).toLocaleString('ru-RU') + ' ₽'; }
  function area(value) { return value == null ? '—' : Number(value).toLocaleString('ru-RU') + ' м²'; }

  function showStats(data, onLine) {
    stats.textContent = (onLine ? 'Собственников на связи: ' + onLine + ' · ' : '') +
      'Звонков: ' + data.calls + ' · собственников подтверждено: ' +
      data.owner + ' · агентов найдено: ' + data.agent + ' · не дозвонились: ' +
      data.no_answer + ' · без итога: ' + data.open;
  }

  function openCodeForm(err) {
    document.getElementById('login-err').textContent = err || '';
    login.hidden = false; codeInput.focus();
  }

  function enter() {
    var body = { code: codeInput.value.trim() };
    if (initData) body.initData = initData;
    post('session', body).then(function (data) {
      if (data._status === 200) { login.hidden = true; load(); return; }
      openCodeForm(data.error || 'Не получилось, попробуйте ещё раз');
    }).catch(function () { openCodeForm('Нет связи с сервером'); });
  }
  document.getElementById('enter').addEventListener('click', enter);
  codeInput.addEventListener('keydown', function (event) { if (event.key === 'Enter') enter(); });

  function card(item) {
    var call = item.call, badge = '';
    if (call === 'owner') badge = '<span class="badge">собственник подтверждён</span>';
    else if (call === 'agent') badge = '<span class="badge bad">агент — исключён</span>';
    else if (call === 'no_answer') badge = '<span class="badge warn">не дозвонились</span>';
    var phoneHref = item.phone ? item.phone.replace(/[^+0-9]/g, '') : '';
    var callBtn = item.phone
      ? '<a class="ghost" id="call-' + encodeURIComponent(item.url) + '" href="tel:' + esc(phoneHref) + '">📞 Позвонить</a>'
      : '<span class="muted">телефона нет в источнике</span>';
    // Собственник на связи (G3): номер собственника из заявки в подборке не
    // приходит — его запрашивает кнопка, и каждое раскрытие пишется в журнал.
    var onLine = item.contact && item.contact.available;
    var lineBadge = onLine ? '<span class="badge line">собственник на связи</span>' : '';
    var contactBox = onLine
      ? '<div class="contact" data-contact="' + esc(item.url) + '">' +
          '<button class="ghost" data-show-contact="1">📞 Показать телефон собственника</button></div>'
      : '';
    return '<article class="card" data-url="' + esc(item.url) + '">' +
      '<div class="price">' + esc(money(item.price)) + ' ' + badge + lineBadge + '</div>' +
      '<div class="row">' + esc(item.rooms_label) + ' · общая ' + esc(area(item.total_area)) +
        ' · кухня ' + esc(area(item.kitchen_area)) + '</div>' +
      '<div class="row muted">этаж ' + (item.floor_number == null ? '—' : item.floor_number) +
        ' из ' + (item.floors_count == null ? '—' : item.floors_count) +
        (item.build_year ? ' · ' + item.build_year + ' г.' : '') + ' · ' + esc(item.city) + '</div>' +
      '<div class="row">' + esc(item.address || '—') + '</div>' +
      '<div class="row phone">' + esc(item.phone || '') + '</div>' +
      contactBox +
      (item.description_short ? '<div class="row muted">' + esc(item.description_short.slice(0, 160)) + '</div>' : '') +
      '<div class="actions">' + callBtn +
        '<a class="ghost" href="' + esc(item.url) + '" target="_blank" rel="noopener">Открыть объявление</a></div>' +
      // Итог звонка отмечается на любой карточке: телефон известен не для всех
      // лотов (у Яндекса номера зашифрованы) — звонят со страницы объявления.
      '<div class="actions"><button class="ghost" data-open="1">Итог звонка ▾</button></div>' +
      '<div class="result" id="result-' + encodeURIComponent(item.url) + '">' +
        '<p>Кто ответил на звонок?</p>' +
        '<button class="ok" data-result="owner">Собственник</button>' +
        '<button class="bad" data-result="agent">Агент</button>' +
        '<button class="ghost" data-result="no_answer">Не дозвонился</button></div>' +
      '</article>';
  }

  function bindCards() {
    // Первый клик по карточке («Позвонить» или «Итог звонка») пишет начало звонка.
    function openResult(cardNode) {
      if (cardNode.getAttribute('data-called')) return;
      cardNode.setAttribute('data-called', '1');
      post('call', { url: cardNode.getAttribute('data-url') });
      var box = cardNode.querySelector('.result');
      if (box) box.classList.add('show');
    }
    Array.prototype.forEach.call(list.querySelectorAll('a[id^="call-"]'), function (link) {
      link.addEventListener('click', function () { openResult(link.closest('.card')); });
    });
    Array.prototype.forEach.call(list.querySelectorAll('button[data-open]'), function (button) {
      button.addEventListener('click', function () { openResult(button.closest('.card')); });
    });
    Array.prototype.forEach.call(list.querySelectorAll('button[data-result]'), function (button) {
      button.addEventListener('click', function () {
        var cardNode = button.closest('.card');
        post('call_result', { url: cardNode.getAttribute('data-url'),
                              result: button.getAttribute('data-result') }).then(function (data) {
          if (data._status === 200) { showStats(data.stats); load(); }
        });
      });
    });
    Array.prototype.forEach.call(list.querySelectorAll('button[data-show-contact]'), function (button) {
      button.addEventListener('click', function () {
        var box = button.parentNode;
        post('contact', { url: box.getAttribute('data-contact') }).then(function (data) {
          if (data._status !== 200) {
            button.textContent = 'телефон недоступен'; button.disabled = true; return;
          }
          var digits = data.phone.replace(/[^+0-9]/g, '');
          box.innerHTML = '<a href="tel:' + esc(digits) + '">📞 Позвонить: ' +
            esc(data.phone_label) + '</a>';
        }).catch(function () { button.textContent = 'Нет связи с сервером'; });
      });
    });
  }

  function query() {
    var city = document.getElementById('city').value;
    var rooms = document.getElementById('rooms').value;
    var onlyLine = document.getElementById('contact').value;
    return '?limit=50' + (lot ? '&lot=' + encodeURIComponent(lot) : '') +
      (city ? '&city=' + encodeURIComponent(city) : '') +
      (rooms ? '&rooms=' + encodeURIComponent(rooms) : '') +
      (onlyLine ? '&contact=1' : '') +
      '&sort=' + document.getElementById('sort').value;
  }

  function load() {
    return get('lots', query()).then(function (data) {
      if (data._status !== 200) { openCodeForm(); return; }
      var citySelect = document.getElementById('city');
      if (!citySelect.options.length) {
        citySelect.innerHTML = '<option value="">Все города</option>';
        (data.cities || []).forEach(function (name) {
          var option = document.createElement('option'); option.value = name;
          option.textContent = name; citySelect.appendChild(option); });
      }
      showStats(data.stats, data.contact_total);
      list.innerHTML = data.items.length
        ? data.items.map(card).join('') : '<div class="empty">Ничего не найдено. Измените фильтры.</div>';
      bindCards();
    }).catch(function () { list.innerHTML = '<div class="empty">Нет связи с сервером</div>'; });
  }
  ['city', 'rooms', 'sort', 'contact'].forEach(function (id) {
    document.getElementById(id).addEventListener('change', function () { lot = null; load(); }); });

  get('me').then(function (data) {
    if (data._status === 200 && data.ok) { load(); return; }
    if (initData) {
      post('session', { initData: initData }).then(function (answer) {
        if (answer._status === 200) { load(); return; }
        openCodeForm(answer.need_code ? 'Введите код доступа — он даст вечный доступ' : answer.error);
      });
      return;
    }
    openCodeForm();
  }).catch(function () { openCodeForm('Нет связи с сервером'); });
})();
</script>
</body>
</html>
"""
