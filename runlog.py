# -*- coding: utf-8 -*-
"""Журнал прогонов парсера: когда и как бегал конвейер — на сайте.

До 16.12.2026 журнал конвейера лежал только в journald на VPS (снаружи не
прочитать), а ленту тревог (alerts.py) и сводку (daily_digest.py) не
показывала ни одна страница. Теперь каждый настоящий прогон оставляет
запись здесь, и страница /status собирает всё вместе.

Файлы, запись атомарная (jsonstore):
- run_log.json     — записи прогонов, старые к новым, держим последние LIMIT;
- runner_live.json — «пульс» конвейера: pid, время старта, идёт ли прогон.
Писатели — конвейер и утренний прогон; запись в run_log.json идёт под
блокировкой соседнего файла (flock; там, где его нет, — без неё).

Запись прогона конвейера (runner.run_cycle): {kind: "cycle", at, mode:
"day"|"night", planned, before, after, new, collected, cian_waiting,
yandex: {cities, pages, blocked}, convert, queued, notes, error, dur_s}.
Утренний прогон (deploy/morning.sh): {kind: "morning", at, dur_s, ok, text}.
Запуск конвейера: {kind: "start", at, text}.
"""
import contextlib
import datetime
import json
import os
import pathlib
import re
import sys
import time

import alerts
import jsonstore
from redact import redact

LIMIT = 500               # записей в журнале (около недели прогонов)
NOTE_LIMIT = 10           # замечаний на прогон
MIN_BEAT_SEC = 120        # пульс без смены состояния — не чаще
SILENT_MIN_DAY = 30       # днём горячий город ходит каждые 7–13 минут
SILENT_MIN_NIGHT = 150    # ночью полный прогон раз в час
STUCK_MIN = 120           # дневной прогон столько идти не может
STUCK_MIN_NIGHT = 240     # ночной прогон идёт без разрыва (23.12.2026):
                          # обычные города ждут свой промежуток внутри одного
                          # прохода, все города — до двух часов
MSK = datetime.timezone(datetime.timedelta(hours=3))

# Какая строка журнала прогона стоит внимания и какого она уровня
TAGS = {"[ОШИБКА]": "error", "[ПРОПУСК]": "warn", "[БЛОК]": "warn",
        "[ОЧИСТКА]": "info"}
WARNINGS = (" на паузе (", "капча на всех запросах")
STATUS_LABELS = {"ok": "норма", "warn": "есть замечания", "fail": "сбой",
                 "skip": "пусто", "start": "старт"}


def _stamp(now=None):
    moment = datetime.datetime.fromtimestamp(
        time.time() if now is None else now, datetime.timezone.utc)
    return moment.isoformat()


def parse_time(iso):
    if not isinstance(iso, str):
        return None
    try:
        return datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def fmt_msk(moment, pattern="%d.%m %H:%M"):
    """Время МСК для страницы."""
    if moment is None:
        return "—"
    return moment.astimezone(MSK).strftime(pattern)


def fmt_age(minutes):
    if minutes is None:
        return "—"
    if minutes < 60:
        return "%d мин" % round(minutes)
    return "%d ч %02d мин" % divmod(round(minutes), 60)


# --- Хранилище ---------------------------------------------------------------

def _read(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def paths(root=None):
    """(журнал, пульс) в data/ корня проекта. Переменные окружения — как у
    runner_state (REALTOR_RUNNER_STATE): тесты подменяют пути через них."""
    folder = os.path.join(root or ".", "data")
    return (os.environ.get("REALTOR_RUNLOG",
                           os.path.join(folder, "run_log.json")),
            os.environ.get("REALTOR_RUNLOG_LIVE",
                           os.path.join(folder, "runner_live.json")))


def _target(path):
    return paths()[0] if path is None else path


def load(path=None):
    """Записи от старых к новым. Файла нет или он битый — пусто."""
    data = _read(_target(path))
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


@contextlib.contextmanager
def _locked(path):
    """Писатели журнала — по очереди: блокировка соседним файлом .lock.
    Открыть не удалось — пишем без неё (потерянная строка лучше
    потерянного прогона)."""
    handle = None
    try:
        lock_path = "%s.lock" % path
        pathlib.Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        handle = pathlib.Path(lock_path).open("a")
    except OSError:
        handle = None
    try:
        if handle is not None:
            try:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError, ValueError):
                pass
        yield
    finally:
        if handle is not None:
            handle.close()


def add(record, path=None):
    """Добавить запись прогона и вернуть её. at (UTC, ISO) ставится, если
    его не задали. Тексты — с маской на токены (redact)."""
    record = dict(record)
    record.setdefault("at", _stamp())
    for key in ("text", "error"):
        if isinstance(record.get(key), str):
            record[key] = redact(record[key])[:400]
    notes = []
    for note in record.get("notes") or []:
        if isinstance(note, dict) and isinstance(note.get("text"), str):
            notes.append(dict(note, text=redact(note["text"])[:240]))
    record["notes"] = notes
    target = _target(path)
    with _locked(target):
        records = load(target)
        records.append(record)
        pathlib.Path(target).parent.mkdir(parents=True, exist_ok=True)
        jsonstore.dump_atomic(target, records[-LIMIT:], indent=1)
    return record


def beat(cycle=None, cities=None, path=None, root=None, now=None, pid=None):
    """Пульс конвейера: файл перезаписывается целиком. cycle — время начала
    идущего прогона (None — конвейер свободен). Без смены состояния пишем не
    чаще раза в MIN_BEAT_SEC: диск VPS медленный, лишние записи ни к чему.
    pid — чей процесс считать конвейером; по умолчанию этот. Циклы с 24.12.2026
    идут в дочернем процессе, а в пульсе должен стоять pid родителя.
    Возвращает состояние в файле."""
    target = paths(root)[1] if path is None else path
    moment = time.time() if now is None else now
    pid = os.getpid() if pid is None else int(pid)
    previous = _read(target)
    if not isinstance(previous, dict):
        previous = {}
    # новый процесс (pid сменился) — новое время старта
    started = (previous.get("started_at")
               if previous.get("pid") == pid else None)
    state = {"pid": pid, "at": _stamp(moment),
             "started_at": started or _stamp(moment),
             "cycle": cycle, "cities": list(cities or [])}
    same = bool(previous) and all(previous.get(key) == state[key]
                                  for key in ("pid", "started_at", "cycle",
                                              "cities"))
    if same:
        # состояние то же — смотрим, когда писали в прошлый раз
        written = parse_time(previous.get("at"))
        same = (written is not None and
                0 <= moment - written.timestamp() < MIN_BEAT_SEC)
    if same:
        return previous
    pathlib.Path(target).parent.mkdir(parents=True, exist_ok=True)
    jsonstore.dump_atomic(target, state, indent=1)
    return state


def pid_alive(pid):
    """Работает ли процесс с этим pid. None — проверить нельзя (не Linux)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if sys.platform.startswith("linux"):
        return os.path.isdir("/proc/%d" % pid)
    return None


# --- Прогон конвейера --------------------------------------------------------

def level_of(text):
    """Уровень строки журнала прогона или None — строка обычная, в журнал
    прогонов не идёт."""
    for tag, level in TAGS.items():
        if text.startswith(tag):
            return level
    if any(mark in text for mark in WARNINGS):
        return "warn"
    return None


def run_status(record):
    """Статус записи журнала: ok | warn | fail | skip | start."""
    kind = record.get("kind")
    if kind == "start":
        return "start"
    if kind == "morning":
        return "ok" if record.get("ok") else "fail"
    if record.get("error") or record.get("convert") == "fail":
        return "fail"
    if any(note.get("level") != "info"
           for note in record.get("notes") or []):
        return "warn"
    yandex = record.get("yandex") if isinstance(record.get("yandex"), dict) \
        else {}
    gathered = bool(record.get("collected")) or bool(yandex.get("cities"))
    return "ok" if gathered else "skip"


def _alert_failure(record):
    """Сбой прогона — и в ленту тревог (там свёртка повторов за час)."""
    reason = record.get("error") or next(
        (note["text"] for note in record.get("notes") or []
         if note.get("level") == "error"), "причина — в замечаниях прогона")
    try:
        alerts.add("[СБОЙ] прогон конвейера (%s, городов: %d) не завершён: %s"
                   % ("ночь" if record.get("mode") == "night" else "день",
                      len(record.get("planned") or []), reason),
                   source="runner")
    except Exception:  # noqa: BLE001 - лента недоступна: скажет журнал
        pass


class Cycle:
    """Один проход конвейера — от начала до записи в журнале
    (см. runner.run_cycle). Строки журнала попадают сюда через note()."""

    def __init__(self, mode="day", planned=(), before=0, root=None, now=None):
        self.started = time.time() if now is None else now
        self.path = paths(root)[0]
        self.report = {}
        self.record = {"kind": "cycle", "at": _stamp(self.started),
                       "mode": mode, "planned": list(planned),
                       "before": to_int(before), "collected": [],
                       "convert": None, "queued": 0}
        self._notes = {}
        self._order = []
        self.error = None       # почему журнал не записался

    def note(self, text):
        """Строка журнала прогона. Одинаковые по смыслу (отличаются городом
        и цифрами) сворачиваются в одну запись со счётчиком."""
        level = level_of(text)
        if level is None:
            return
        head, sep, reason = text.partition(": ")
        if not sep:
            head, reason = "", text
        tag = head.split(" ", 1)[0] if head.startswith("[") else ""
        key = (level, tag, re.sub(r"\d+", "#", reason))
        if key in self._notes:
            self._notes[key]["n"] += 1
            return
        if len(self._order) >= NOTE_LIMIT:
            self.record["notes_more"] = to_int(
                self.record.get("notes_more")) + 1
            return
        self._notes[key] = {"level": level, "n": 1,
                            "text": ("%s %s" % (tag, reason)).strip()
                            if tag else text}
        self._order.append(key)

    def fail(self, text):
        self.record["error"] = text

    def close(self, now=None):
        """Записать прогон в журнал. Возврат — статус (run_status) либо None,
        если журнал не записался (ошибка — в self.error): журнал прогонов не
        должен ронять цикл. Сбой прогона уходит и в ленту тревог."""
        record = self.record
        ended = time.time() if now is None else now
        record["dur_s"] = int(round(ended - self.started))
        record["new"] = max(0, to_int(record.get("after"))
                            - to_int(record.get("before")))
        record["notes"] = [self._notes[key] for key in self._order]
        record.update(self.report)
        status = run_status(record)
        record["ok"] = status in ("ok", "warn")
        try:
            add(record, self.path)
        except Exception as error:  # noqa: BLE001 - журнал не роняет цикл
            self.error = "%s: %s" % (type(error).__name__, error)
            return None
        if status == "fail":
            _alert_failure(record)
        return status


# --- Сводка для страницы -----------------------------------------------------

def _night(now):
    """Ночная смена 23:00–07:00 МСК — как runner.is_night: ночной прогон
    идёт без разрыва, поэтому и терпения больше."""
    hour = now.astimezone(MSK).hour
    return hour >= 23 or hour < 7


def runner_state(live, last_end, now):
    """Как себя чувствует конвейер -> (код, пояснение).
    Коды: unknown | down | stuck | busy | silent | ok."""
    if not isinstance(live, dict):
        return "unknown", "конвейер ещё не писал о себе"
    if pid_alive(live.get("pid")) is False:
        return "down", "процесс конвейера не найден — systemd перезапустит его сам"
    cycle = parse_time(live.get("cycle"))
    if cycle is not None:
        minutes = max(0.0, (now - cycle).total_seconds() / 60.0)
        stuck = STUCK_MIN_NIGHT if _night(cycle) else STUCK_MIN
        if minutes > stuck:
            return "stuck", ("прогон идёт %s — дольше %d минут не бывает, "
                             "конвейер завис" % (fmt_age(minutes), stuck))
        return "busy", "идёт прогон с %s МСК, городов: %d" % (
            fmt_msk(cycle), len(live.get("cities") or []))
    stamps = [stamp for stamp in (parse_time(live.get("at")), parse_time(last_end))
              if stamp is not None]
    if not stamps:
        return "unknown", "прогонов ещё не было"
    limit = SILENT_MIN_NIGHT if _night(now) else SILENT_MIN_DAY
    minutes = max(0.0, (now - max(stamps)).total_seconds() / 60.0)
    if minutes > limit:
        return "silent", "конвейер молчит %s (норма — до %d минут)" % (
            fmt_age(minutes), limit)
    return "ok", "работает, ждёт следующего хода по расписанию"


LONG_AGO = datetime.datetime.min.replace(
    tzinfo=datetime.timezone.utc)


def _newest_first(records):
    """Записи от новыхых к старым — по времени начала прогона (в файле
    писатели конвейера и утреннего прогона могут стоять не по порядку)."""
    ordered = sorted(
        (dict(item, status=run_status(item)) for item in records),
        key=lambda row: parse_time(row.get("at")) or LONG_AGO, reverse=True)
    return ordered


def view(folder, limit=60, now=None):
    """Сводка для страницы /status: состояние конвейера, последние прогоны,
    итоги за сутки, лента тревог. folder — каталог с run_log.json,
    runner_live.json и alerts.json."""
    moment = datetime.datetime.fromtimestamp(
        time.time() if now is None else now, datetime.timezone.utc)
    records = load(os.path.join(folder, "run_log.json"))
    live = _read(os.path.join(folder, "runner_live.json"))
    if not isinstance(live, dict):
        live = {}
    ordered = _newest_first(records)
    rows = ordered[:max(1, min(200, to_int(limit)))]
    # последний прогон — среди всех записей, а не только показанных
    last_run = next((row for row in ordered if row.get("kind") == "cycle"),
                    None)
    last_end = None
    if last_run is not None:
        start = parse_time(last_run.get("at"))
        if start is not None:
            last_end = (start + datetime.timedelta(
                seconds=to_int(last_run.get("dur_s")))).isoformat()
    code, text = runner_state(live, last_end, moment)
    day_ago = moment - datetime.timedelta(hours=24)
    totals = {"runs": 0, "failed": 0, "new": 0, "queued": 0}
    for item in records:
        start = parse_time(item.get("at")) if item.get("kind") == "cycle" else None
        if start is None or start < day_ago:
            continue
        totals["runs"] += 1
        totals["failed"] += 1 if run_status(item) == "fail" else 0
        totals["new"] += to_int(item.get("new"))
        totals["queued"] += to_int(item.get("queued"))
    feed = os.path.join(folder, "alerts.json")
    return {
        "generated_at": _stamp(moment.timestamp()),
        "runner": {"state": code, "text": text, "pid": live.get("pid"),
                   "started_at": live.get("started_at")},
        "last_run": last_run,
        "totals": totals,
        "runs": rows,
        "alert_counts": alerts.summary(24, now=moment.timestamp(), path=feed),
        "alerts": alerts.latest(30, path=feed),
    }
