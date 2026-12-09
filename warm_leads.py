# -*- coding: utf-8 -*-
"""Тёплые клиенты v2: заявка собственника с контактом, карточка лида.

Хранилище: SQLite (WARM_LEADS_DB, по умолчанию warm_leads.db).
Дубли: у пользователя может быть ровно один необработанный лид.
Контакт (план B, G1): телефон — только с явного согласия собственника,
адрес и ссылка на объявление — по желанию.
Анти-спам: пауза между заявками, окно и порог на одного пользователя.
Каждая попытка оставить заявку пишется в журнал запросов (без номеров).
Доставка: лог-файл + (при наличии) отправка прямо из бота (send-колбэк).
Время — МСК (UTC+3, летнего перевода нет).
"""
import datetime
import os
import re
import sqlite3
from urllib.parse import quote

DB_PATH = os.getenv("WARM_LEADS_DB", "warm_leads.db")
LOG_PATH = os.getenv("WARM_LEADS_LOG", os.path.join("data", "warm_leads_log.txt"))
REQUEST_LOG_PATH = os.getenv("WARM_LEADS_REQUEST_LOG",
                             os.path.join("data", "leads_requests.txt"))
MINIAPP_URL = os.getenv("MINIAPP_URL", "https://techspendaudit.com/app").rstrip("/")
MSK = datetime.timezone(datetime.timedelta(hours=3))

# Статусы заявки: new — новая; handled — риэлтор обработал в боте; owner /
# no_answer / agent — итог звонка из Mini App (G3). «Агент» — звонить больше
# некому: контакт такого лота в Mini App не показывается.
STATUSES = ("new", "handled", "owner", "no_answer", "agent")
OFF_STATUSES = ("agent",)

# Анти-спам (так же, как в референсе SamoletPlus): пауза между заявками
# одного пользователя, окно и порог — сколько заявок за окно он может оставить.
LEAD_COOLDOWN_SEC = 10 * 60
SPAM_WINDOW_SEC = 24 * 3600
SPAM_THRESHOLD = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT,
    city TEXT,
    rooms TEXT,
    area REAL,
    floor TEXT,
    price_wish TEXT,
    deadline TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL,
    contact_phone TEXT,
    contact_via TEXT,
    consent_at TEXT,
    address TEXT,
    listing_ref TEXT
)
"""

# Колонки контакта (G1). В базах v1 их нет — _conn добавляет недостающие.
CONTACT_COLUMNS = (
    "contact_phone TEXT",   # +7XXXXXXXXXX — только то, что передал собственник
    "contact_via TEXT",     # telegram — кнопкой «Отправить номер», typed — вручную
    "consent_at TEXT",      # момент согласия на звонок, МСК, с секундами
    "address TEXT",
    "listing_ref TEXT",     # ссылка на объявление в том виде, как её прислали
)

# Связка с лотом (G2): listing_id — url строки listings.
LINK_COLUMNS = (
    "listing_id TEXT",
    "linked_at TEXT",
    "link_via TEXT",        # ref — по ссылке из заявки, pick — собственник выбрал карточку
)

LEAD_COLUMNS = ("id, user_id, username, city, rooms, area, floor, price_wish, "                "deadline, status, created_at, contact_phone, contact_via, "
                "consent_at, address, listing_ref, listing_id, linked_at, "
                "link_via")


def normalize_phone(text):
    """'+7 (916) 123-45-67', '8 916 123-45-67', '9161234567' -> '+79161234567'.
    Не номер (цифр мало или много) -> None."""
    raw = (text or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        if digits.startswith("7"):
            return "+7" + digits[1:] if len(digits) == 11 else None
        return "+" + digits if 8 <= len(digits) <= 15 else None
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    return None


def format_phone(phone):
    """'+79161234567' -> '+7 916 123-45-67'; прочее — как есть."""
    digits = (phone or "").lstrip("+")
    if phone and phone.startswith("+7") and len(digits) == 11:
        return "+7 %s %s-%s-%s" % (digits[1:4], digits[4:7], digits[7:9], digits[9:11])
    return phone


# Тексты миграций собираются один раз при импорте — и только из справочников
# колонок этого модуля (DDL в SQLite не параметризуется): в execute() попадает
# готовая строка из этого словаря, а не имя колонки.
_MIGRATIONS = {decl.split()[0]: "ALTER TABLE leads ADD COLUMN %s" % decl
               for decl in CONTACT_COLUMNS + LINK_COLUMNS}


def _conn(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(leads)")]
    for name, statement in _MIGRATIONS.items():
        if name not in cols:
            conn.execute(statement)
    conn.commit()
    return conn


def lot_url(listing_id):
    """Ссылка на карточку лота в Mini App."""
    return "%s?lot=%s" % (MINIAPP_URL, quote(listing_id or "", safe=""))


def link_lead(lead_id, user_id, listing_id, via="ref", db_path=None):
    """Привязать заявку к лоту. Только свою заявку (user_id) — чужую кнопкой
    «Это моя квартира» не прицепить. -> True, если заявка найдена."""
    path = db_path or DB_PATH
    stamp = datetime.datetime.now(MSK)
    conn = _conn(path)
    try:
        cur = conn.execute(
            "UPDATE leads SET listing_id=?, linked_at=?, link_via=? "
            "WHERE id=? AND user_id=?",
            (listing_id, stamp.isoformat(timespec="seconds"),
             via, lead_id, user_id))
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount > 0:
        _log_request(None, user_id, "link_" + via, lead_id, stamp)
    return cur.rowcount > 0


def set_status(lead_id, status, db_path=None):
    """Сменить статус заявки (итог звонка, обработка). -> True, если изменена."""
    if status not in STATUSES:
        raise ValueError("неизвестный статус заявки: %r" % status)
    path = db_path or DB_PATH
    conn = _conn(path)
    try:
        cur = conn.execute("UPDATE leads SET status=? WHERE id=? AND status<>?",
                           (status, lead_id, status))
        conn.commit()
    finally:
        conn.close()
    return cur.rowcount > 0


def _log_request(path, user_id, outcome, lead_id, now):
    """Журнал запросов: кто, когда, с каким итогом. Ошибка записи не должна
    мешать оставить заявку."""
    try:
        path = path or REQUEST_LOG_PATH
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s user=%s outcome=%s lead=%s\n" % (
                now.isoformat(timespec="seconds"), user_id, outcome,
                lead_id if lead_id is not None else "-"))
    except OSError:
        pass


def log_view(viewer, lead_ids, path=None):
    """Кто смотрел карточки с контактами (каждое раскрытие — строка)."""
    now = datetime.datetime.now(MSK)
    for lead_id in lead_ids or []:
        _log_request(path, viewer, "view", lead_id, now)


def save_lead(user_id, payload, db_path=None, request_log=None):
    """-> (результат, id лида | None). Результат: new | exists | cooldown |
    spam. Телефон без согласия не сохраняется — ValueError."""
    path = db_path or DB_PATH
    now = payload.get("now") or datetime.datetime.now(MSK)
    phone = payload.get("contact_phone")
    consent_at = payload.get("consent_at")
    if phone and not consent_at:
        _log_request(request_log, user_id, "no_consent", None, now)
        raise ValueError("телефон сохраняется только с согласием собственника")
    created_at = now.isoformat(timespec="minutes")
    conn = _conn(path)
    try:
        row = conn.execute(
            "SELECT id FROM leads WHERE user_id=? AND status='new'",
            (user_id,)).fetchone()
        if row:
            outcome = "exists", row[0]
        else:
            verdict = _spam_verdict(conn, user_id, now)
            if verdict:
                outcome = verdict, None
            else:
                cur = conn.execute(
                    "INSERT INTO leads (user_id, username, city, rooms, area, "
                    "floor, price_wish, deadline, status, created_at, "
                    "contact_phone, contact_via, consent_at, address, "
                    "listing_ref) VALUES (?,?,?,?,?,?,?,?,'new',?,?,?,?,?,?)",
                    (user_id, payload.get("username"), payload.get("city"),
                     payload.get("rooms"), payload.get("area"),
                     payload.get("floor"), payload.get("price_wish"),
                     payload.get("deadline"), created_at, phone,
                     payload.get("contact_via") if phone else None,
                     consent_at, payload.get("address"),
                     payload.get("listing_ref")))
                conn.commit()
                outcome = "new", cur.lastrowid
    finally:
        conn.close()
    _log_request(request_log, user_id, outcome[0], outcome[1], now)
    return outcome


def _spam_verdict(conn, user_id, now):
    """'cooldown' | 'spam' | None — по прежним заявкам этого пользователя."""
    recent = []
    for (created_at,) in conn.execute(
            "SELECT created_at FROM leads WHERE user_id=? ORDER BY id",
            (user_id,)):
        try:
            moment = datetime.datetime.fromisoformat(created_at)
        except ValueError:
            continue
        if (now - moment).total_seconds() <= SPAM_WINDOW_SEC:
            recent.append(moment)
    if not recent:
        return None
    if (now - max(recent)).total_seconds() < LEAD_COOLDOWN_SEC:
        return "cooldown"
    if len(recent) >= SPAM_THRESHOLD:
        return "spam"
    return None


def get_lead(user_id, db_path=None):
    path = db_path or DB_PATH
    conn = _conn(path)
    try:
        row = conn.execute(
            "SELECT %s FROM leads WHERE user_id=? ORDER BY id DESC LIMIT 1"
            % LEAD_COLUMNS, (user_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None, ""
    return row, build_card(row)


def build_card(row, ref=None):
    """row — строка LEAD_COLUMNS (sqlite3.Row). ref: текущее время МСК
    (по умолчанию — сейчас)."""
    city, rooms, area, floor = row["city"], row["rooms"], row["area"], row["floor"]
    price_wish, deadline = row["price_wish"], row["deadline"]
    created_at = row["created_at"]
    phone, via, consent_at = (row["contact_phone"], row["contact_via"],
                              row["consent_at"])
    address, listing_ref = row["address"], row["listing_ref"]
    listing_id = row["listing_id"]
    ref = ref or datetime.datetime.now(MSK)
    created = datetime.datetime.fromisoformat(created_at)
    parts = []
    if rooms:
        parts.append("%s-к" % rooms)
    if area:
        parts.append("%g м²" % area)
    if floor:
        parts.append(floor)
    if city:
        parts.append(city)
    obj = ", ".join(parts)
    lines = ["Собственник: согласен на звонок риэлтора"]
    if obj:
        lines.append("Объект: %s" % obj)
    if address:
        lines.append("Адрес: %s" % address)
    if listing_ref:
        lines.append("Объявление: %s" % listing_ref)
    if listing_id:
        lines.append("Карточка в Mini App: %s" % lot_url(listing_id))
    if price_wish:
        lines.append("Ожидаемая цена: %s" % price_wish)
    if deadline:
        lines.append("Срок: продам в %s" % deadline)
    if phone:
        how = {"telegram": "кнопкой Telegram", "typed": "вручную"}.get(via, "")
        consent = "согласие %s" % _when(consent_at) if consent_at \
            else "согласие не зафиксировано"
        lines.append("Телефон: %s — передал сам%s, %s" % (
            format_phone(phone), " (%s)" % how if how else "", consent))
    hhmm = created.strftime("%H:%M")
    if created.date() == ref.date():
        mark = "сегодня"
    elif (ref.date() - created.date()).days == 1:
        mark = "вчера"
    else:
        mark = created.strftime("%d.%m")
    lines.append("Готовность: сам нажал «нужна помощь» %s в %s" % (mark, hhmm))
    return "\n".join(lines)


def _when(iso_text):
    """'2026-12-03T06:30:00+03:00' -> '03.12 в 06:30'."""
    try:
        moment = datetime.datetime.fromisoformat(iso_text)
    except (TypeError, ValueError):
        return str(iso_text)
    return "%s в %s" % (moment.strftime("%d.%m"), moment.strftime("%H:%M"))


def mark_handled(user_id, db_path=None):
    return _mark("user_id", user_id, db_path)


def mark_handled_id(lead_id, db_path=None):
    return _mark("id", lead_id, db_path)


def _mark(field, value, db_path):
    path = db_path or DB_PATH
    conn = _conn(path)
    try:
        cur = conn.execute(
            "UPDATE leads SET status='handled' WHERE %s=? AND status='new'"
            % field, (value,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_leads(status="new", limit=10, db_path=None):
    path = db_path or DB_PATH
    conn = _conn(path)
    try:
        return conn.execute(
            "SELECT %s FROM leads WHERE status=? ORDER BY id DESC LIMIT ?"
            % LEAD_COLUMNS, (status, limit)).fetchall()
    finally:
        conn.close()


def deliver(card, log_path=None, send=None):
    log_path = log_path or LOG_PATH
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(datetime.datetime.now(MSK).isoformat(timespec="seconds")
                + " " + card.replace("\n", " | ") + "\n")
    if send:
        send(card)
