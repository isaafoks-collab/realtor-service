# -*- coding: utf-8 -*-
"""Runner скоростного контура (A1/A2/A4/A5) — бесконечный цикл для VPS.

Расписание (deploy/config.yaml, МСК):
- Одинцово: каждые 10 минут от предыдущего опроса днём, 07:00–23:00 (джиттер
  ±30 с; цикл длиннее 10 минут отодвигает следующий опрос до своего конца).
  24.12.2026: метка «когда опрашивали» перенесена с конца цикла (после
  конвертации) на момент опроса — раньше фактический интервал был 20–26 минут;
- Москва и прочие города МО: раз в час, по одному городу за цикл;
- ночью (23:00–07:00): полный прогон всех городов, и новый цикл не начинается,
  пока не собраны города предыдущего (23.12.2026; раньше циклы шли без паузы —
  до 62 конвертаций за ночь, сайт всю ночь был под нагрузкой).

С 24.12.2026 раннер — супервизор: сам он только ждёт такта и запускает каждый
цикл дочерним процессом (spawn_cycle). Живой процесс, который грузил буфер
141 МБ и конвертировал базу, на 890 МБ не помещался: после цикла в нём
оставался ~1 ГБ освобождённых объектов, конвертер выталкивал их в своп, и
следующая загрузка буфера минутами читала этот мусор обратно.

Сбор: ЦИАН через API поиска (parser_cian.collect_city_api: новейшие по дате
публикации собственники, дозатор запросов — у API есть лимит с одного IP) +
Яндекс (collect_cities; капча на IP дата-центра — после сплошной капчи пауза)
→ data/listings.json → json_to_db.py (заполняет detected_at/published_at).
Новые собственники (verdict=1) попадают в notify_queue (db_schema).
Быстрый вход (24.12.2026, блок «Скорость»): новые лоты горячего города
пишутся в базу сразу после его опроса (fast_enter), полная конвертация в
конце цикла остаётся сверкой.

Надёжность (H1-H3): ошибка одного города не роняет цикл, каждый выход
в сеть под таймаутами и повторами, зависший запрос не подвешивает цикл.
"""
import contextlib
import gc
import io
import json
import os
import pathlib
import random
import sqlite3
import subprocess
import sys
import time as time_mod
from datetime import datetime, timedelta, timezone

import yaml

import alerts
import db_schema
import jsonstore
import metrics
import runlog
from owner_classifier import OWNER_SQL
from redact import redact

ROOT = os.path.dirname(os.path.abspath(__file__))
MSK = timezone(timedelta(hours=3))
CONFIG_PATH = os.environ.get("REALTOR_CONFIG",
                             os.path.join(ROOT, "deploy", "config.yaml"))
DB_PATH = "listings.db"
# Обычные города ходят в ЦИАН не чаще одного запроса в REGULAR_GAP секунд.
# 30.12.2026 (пожар капч): было 150 с (24 в час). После скоростных деплоев
# 24.12 нагрузка на API выросла до ~30 запросов в час круглосуточно (~700 в
# сутки против 95 в сутки 23.12) — и через сутки ЦИАН закрыл IP. Ставим
# 600 с (6 в час): ночной проход 46 городов — ~7,7 часа; вместе с горячим
# городом (раз в 20 минут) и Москвой — около 240 запросов в сутки, близко
# к режиму, который держался неделю (23→24.12, ~250 в сутки).
REGULAR_GAP = 600.0
YANDEX_BLOCK_MINUTES = 15
# Яндекс после сплошной капчи отдыхает YANDEX_BLOCK_MINUTES: с IP
# дата-центра проходит лишь запрос из десяти (счётчик 29.12: 30 485 капч
# против 1 478 страниц).
# Каждый следующий обход подряд со сплошной капчей удваивает паузу Яндекса,
# до этого предела (минуты). 29→30.12.2026: 22 обхода подряд через каждые
# 16 минут получали капчу на всех запросах — ~90 капч в сутки, ни одной страницы.
YANDEX_BLOCK_MAX_MINUTES = 240
# Предел конвертации, секунды: обычно она занимает 3–8 минут, а под нагрузкой
# деплоя не уложилась в 900 — цикл упал по таймауту (17.12.2026).
CONVERT_TIMEOUT = 1800
# Горячему городу до опроса не больше стольких секунд — такт пережидает его и
# цикл начинается уже с городом (24.12.2026).
HOT_LEAD_SEC = 240.0
# Диск проверяется раз в час: с порога alerts.DISK_THRESHOLD_PCT — тревога в
# ленту сайта (17.12.2026: журнал без лимита съел 773 МБ, проверки не было).
DISK_CHECK_SEC = 3600

# Журнал прогона на сайте (runlog.Cycle), пока идёт настоящий прогон; иначе
# None, и log() пишет только в журнал сервера.
_NOTE_SINK = None
# pid родителя-супервизора, если этот процесс — цикл (spawn_cycle): в пульсе
# конвейера должен стоять он, а не короткоживущий процесс цикла.
_PARENT_PID = None


def log(msg):
    # секреты из текста ошибки в журнал не попадают (redact): git печатает
    # адрес удалённого репозитория с токеном
    text = redact(msg)
    if _NOTE_SINK is not None:
        _NOTE_SINK.note(text)
    print("[%s] %s" % (datetime.now(MSK).strftime("%d.%m %H:%M:%S"), text),
          flush=True)


def load_config(path=CONFIG_PATH):
    return yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8"))


def msk_now():
    return datetime.now(MSK)


def is_night(now):
    """Ночная тишина (A5): 23:00–07:00 уведомления копятся в очереди."""
    return now.hour >= 23 or now.hour < 7


def city_due(city, last_ts, now_ts, interval_minutes, jitter=30.0):
    """True, если до города дошёл ход: интервал ± джиттер; впервой раз — сразу."""
    if last_ts is None:
        return True
    target = interval_minutes * 60.0
    return (now_ts - last_ts) >= target + random.uniform(-jitter, jitter)


def pick_due(cities, last_runs, now_ts, interval_minutes, jitter=30.0):
    return [c for c in cities
            if city_due(c, last_runs.get(c), now_ts, interval_minutes, jitter)]


def cycle_plan(cfg, now, last_runs=None, jitter=30.0):
    """План цикла. Ночью — полный прогон (interval из cfg[night]),
    днём — каждая зона со своим интервалом и своими «на ход» городами."""
    last_runs = last_runs or {}
    hot_cfg = cfg["hot"]
    reg_cfg = cfg["regular"]
    moscow_cfg = cfg.get("moscow") or {"cities": [],
                                       "interval_minutes": reg_cfg["interval_minutes"]}
    now_ts = now.timestamp()
    if is_night(now):
        all_cities = list(dict.fromkeys(
            hot_cfg["cities"] + moscow_cfg["cities"] + reg_cfg["cities"]))
        interval = cfg["night"]["every_minutes"] * 60.0
        # Полный прогон — раз в interval, а не один за другим (03.12.2026: на
        # VPS проходы по 46 городов шли всю ночь без паузы). Ориентир — самый
        # старый выход города: после полного прогона он свежий у всех. Город,
        # который ещё ни разу не выходил, — повод пройти всех.
        stamps = [last_runs[city] for city in all_cities if city in last_runs]
        if all_cities and len(stamps) == len(all_cities) and \
                now_ts - min(stamps) < interval + random.uniform(-jitter, jitter):
            all_cities = []
        return {"kind": "night", "all": all_cities, "interval": interval}
    return {
        "kind": "day",
        "hot": pick_due(hot_cfg["cities"], last_runs, now_ts,
                        hot_cfg["interval_minutes"], jitter),
        "regular": pick_due(reg_cfg["cities"], last_runs, now_ts,
                            reg_cfg["interval_minutes"], jitter),
        "moscow": pick_due(moscow_cfg["cities"], last_runs, now_ts,
                           moscow_cfg["interval_minutes"], jitter),
        "intervals": {"hot": hot_cfg["interval_minutes"] * 60.0,
                      "regular": reg_cfg["interval_minutes"] * 60.0,
                      "moscow": moscow_cfg["interval_minutes"] * 60.0},
    }


def run_convert(root):
    """Конвертер JSON → БД (заполняет detected_at/published_at у новых)."""
    proc = subprocess.run(
        [sys.executable, os.path.join(root, "json_to_db.py")], cwd=root,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=CONVERT_TIMEOUT, env=dict(os.environ, PYTHONUTF8="1"))
    ok = proc.returncode == 0
    if not ok:
        log("[ОШИБКА] json_to_db: код %s: %s" %
            (proc.returncode, ((proc.stderr or "") + (proc.stdout or ""))[-300:]))
    return ok


def category_of(rooms):
    try:
        n = int(str(rooms or ""))
    except (TypeError, ValueError):
        n = 0
    if n in (1, 2, 3):
        return "%s-комн" % n
    return "другое"


def queue_new_owners(db_path=DB_PATH, since_iso=None, period_kind="day"):
    """Новые собственники (verdict=1) за цикл → notify_queue (A5)."""
    conn = sqlite3.connect(db_path)
    try:
        db_schema.ensure(conn)
        rows = conn.execute(
            "SELECT url, city, rooms FROM listings "
            "WHERE %s AND price IS NOT NULL AND detected_at >= ?" % OWNER_SQL,
            (since_iso,)).fetchall()
        now_iso = datetime.now(timezone.utc).isoformat()
        chat_id = os.getenv("REALTOR_CHAT_ID", "")
        for url, city, rooms in rows:
            db_schema.queue_notice(conn, url, category_of(rooms),
                                   chat_id, now_iso)
        if rows:
            log("[ОЧЕРЕДЬ] новых собственников: %d (%s)" %
                (len(rows), "ночь — копим до утра" if period_kind == "night"
                 else "день — к отправке"))
    finally:
        conn.close()
    return rows


def git_push_db(root, interval_minutes=15, last_push=None):
    """Пушит listings.db в git не чаще interval; перед push — pull --rebase.
    Токен — из env (deploy/env.example). Отвалившийся push не роняет цикл."""
    now_ts = time_mod.time()
    if last_push is not None and now_ts - last_push < interval_minutes * 60:
        return last_push
    token = os.getenv("GITHUB_REPO_TOKEN")
    if not token:
        return last_push or now_ts
    remote = "https://x-access-token:%s@github.com/isaafoks-collab/realtor-service.git" % token
    env = dict(os.environ, PYTHONUTF8="1", GIT_TERMINAL_PROMPT="0")

    def git(*args):
        proc = subprocess.run(["git", *args], cwd=root, env=env,
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
        if proc.returncode != 0:
            log("[GIT] %s: не удалось (%s)" %
                (args[0], ((proc.stdout or "") + (proc.stderr or ""))[-200:]))
        return proc.returncode == 0

    try:
        if not git("add", DB_PATH):
            return now_ts
        dirty_proc = subprocess.run(["git", "diff", "--cached", "--quiet"],
                                    cwd=root, env=env, capture_output=True)
        if dirty_proc.returncode == 0:
            return now_ts
        if git("-c", "user.name=realtor-runner",
               "-c", "user.email=runner@realtor.service",
               "commit", "-m", "runner: база объявлений"):
            git("pull", "--rebase", remote, "main")
            git("push", remote, "main")
            log("[GIT] база обновлена в git")
    except Exception as e:
        log("[GIT] сбой: %s: %s" % (type(e).__name__, e))
    return now_ts


def fast_enter(root, data, fresh):
    """Быстрый вход (24.12.2026, блок «Скорость»): новые лоты горячего города
    — сразу в базу, не дожидаясь конца цикла.

    Горячий город опрашивается первым, но до базы его лоты доходили только
    после остальных городов, выгрузки JSON и полной конвертации: Одинцово
    днём, медиана задержки «публикация → в базе» 29 минут, в пределах 15
    минут — 8 лотов из 100. Здесь пишутся только новые записи (convert с
    focus): статистика классификатора считается по всему буферу, поэтому
    вердикт тот же, что даст полная конвертация в конце цикла, — она остаётся
    сверкой. fresh — {id: запись} из data["listings"].

    Ошибка быстрого входа не роняет цикл: лоты войдут полной конвертацией.
    Выключатель — REALTOR_FAST_ENTER=0. Возвращает (записано лотов, секунды).
    """
    fresh = fresh or {}
    if not fresh or os.environ.get("REALTOR_FAST_ENTER") == "0":
        return 0, 0.0
    started = time_mod.time()
    try:
        import json_to_db
        conn = sqlite3.connect(os.path.join(root, DB_PATH), timeout=60)
        try:
            db_schema.ensure(conn)
            with contextlib.redirect_stdout(io.StringIO()):
                summary = json_to_db.convert(conn, data["listings"],
                                             data.get("owners") or [],
                                             focus=fresh)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - быстрая дорожка второстепенна
        log("[ОШИБКА] быстрый вход: %s: %s" % (type(e).__name__, e))
        return 0, time_mod.time() - started
    return summary["new"] + summary["updated"], time_mod.time() - started


def cian_order(cities, state, hot):
    """Города в порядке обхода ЦИАН: горячий первым, остальные — от самого
    давно не собиравшегося к свежему (кто не влез в бюджет API, тот и
    окажется первым в следующем цикле)."""
    stamps = {key: value for key, value in state.items()
              if isinstance(value, (int, float))}
    return sorted(cities, key=lambda city: (city not in hot, stamps.get(city, 0)))


def city_interval(city, plan):
    """Интервал обращения к ЦИАН по городу, секунды. Ночью все города — как
    полный ночной прогон, иначе горячий город ходил бы в API каждый тик."""
    if plan["kind"] == "night":
        return plan["interval"]
    for group in ("hot", "moscow", "regular"):
        if city in plan[group]:
            return plan["intervals"][group]
    return plan["intervals"]["regular"]


def yandex_targets(cities, stamps, now_ts, interval, limits=None, block_until=0.0):
    """Города, которым пора в Яндекс: общая пауза после сплошной капчи не
    кончилась — никого; иначе город ждёт свой интервал (у горячего города
    он короче — limits[город])."""
    if now_ts < block_until:
        return []
    limits = limits or {}
    return [city for city in cities
            if now_ts - float(stamps.get(city) or 0) >= limits.get(city, interval)]


def collect(cities, data, root, seen, cfg=None, plan=None, now=None, pace=False):
    """Сбор по городам: ЦИАН через API, затем Яндекс. Ошибка города не роняет
    цикл.

    ЦИАН: один запрос на город за цикл, в порядке cian_order; обычные города
    — не чаще одного запроса в REGULAR_GAP секунд, чтобы горячий город всегда
    укладывался в бюджет API (parser_cian.API_BUDGET_PER_HOUR). API на паузе
    (капча, лимит) — остальные города не штурмуем, придём следующим циклом.
    pace — ночной прогон без разрыва (23.12.2026): обычный город, которому рано
    из-за REGULAR_GAP, не откладывается на следующий цикл, а ждёт свой
    промежуток здесь же — новый цикл (и конвертация) не начинается, пока не
    собраны города этого. С 07:00 МСК ночной сбор останавливается: города
    переходят к дневному расписанию.
    Возвращает (собранные ЦИАНом города, состояние для runner_state):
    только собранные считаются «на ход» отработавшими."""
    import parser_cian
    import parser_yandex
    from httpclient import session as make_session

    cfg = cfg or {}
    plan = plan or {"kind": "day", "hot": [], "moscow": [], "regular": cities,
                    "intervals": {"hot": 600.0, "moscow": 3600.0, "regular": 3600.0}}
    clock = time_mod.time if now is None else now
    hot = set((cfg.get("hot") or {}).get("cities") or [])
    state = runner_get_last(root)
    sess = make_session()
    sess.headers.update({"User-Agent": parser_cian.UA,
                         "Accept-Language": "ru-RU,ru;q=0.9",
                         "Referer": "https://www.cian.ru/"})
    listings = data["listings"]
    owners = {str(lid): "" for lid in data["owners"]}
    done, waiting = [], 0
    collected_at = {}
    entered_total = 0
    last_regular = float(state.get("cian_regular_last") or 0)
    for city in cian_order(cities, state, hot):
        if pace and not is_night(msk_now()):
            log("[НОЧЬ] утро — ночной прогон закончен, остальные города "
                "соберёт дневное расписание")
            break
        rid = parser_cian.region_id_for(city)
        if rid is None:
            # своего региона в ЦИАН нет: город собирает только Яндекс
            done.append(city)
            continue
        interval = city_interval(city, plan)
        if clock() - float(state.get(city) or 0) < interval * 0.7:
            continue
        gap_left = REGULAR_GAP - (clock() - last_regular)
        if city not in hot and gap_left > 0:
            if not pace:
                continue
            log("[НОЧЬ] до следующего обычного города %d с (%s)"
                % (int(gap_left), city))
            time_mod.sleep(gap_left)
        was_lids = frozenset(listings) if city in hot else ()
        was_owners = frozenset(owners) if city in hot else ()
        polled_at = clock()
        try:
            result = parser_cian.collect_city_api(sess, city, rid, listings, owners,
                                                  seen, log=log)
        except Exception as e:
            log("[ОШИБКА] ЦИАН %s: %s: %s" % (city, type(e).__name__, e))
            result = None
        if result is None:
            waiting += 1
            if parser_cian.api_blocked():
                break
            continue
        done.append(city)
        # время города — момент опроса, а не конец цикла (см. run_cycle)
        collected_at[city] = polled_at
        if city not in hot:
            last_regular = clock()
        else:
            # новые лоты горячего города (впервые увиденные или впервые как
            # собственник) — в базу сразу, см. fast_enter
            fresh = {lid: listings[lid] for lid in listings
                     if lid not in was_lids
                     or (owners.get(lid) and lid not in was_owners)}
            if fresh:
                entered, spent = fast_enter(
                    root, {"listings": listings, "owners": list(owners)}, fresh)
                if entered:
                    log("[БЫСТРО] %s: %d новых лотов сразу в базе (%.1f с)"
                        % (city, entered, spent))
                    entered_total += entered
        parser_yandex.pause(2)
    data["owners"] = list(owners)
    if waiting and parser_cian.api_blocked():
        pause_left, reason, _ = parser_cian.api_status()
        until = (msk_now() + timedelta(seconds=pause_left)).strftime("%d.%m %H:%M")
        log("[ЦИАН] API на паузе (%s): %d городов ждут до %s" % (
            reason or "лимит", waiting, until))

    yandex_cfg = cfg.get("yandex") or {}
    yandex_interval = float(yandex_cfg.get("interval_minutes", 60)) * 60.0
    limits = {city: min(city_interval(city, plan), yandex_interval) for city in hot}
    stamps = dict(state.get("yandex") or {})
    block_until = float(state.get("yandex_block_until") or 0)
    streak = int(state.get("yandex_block_streak") or 0)
    stats_total = dict(state.get("yandex_stats") or {})
    # 31.12.2026, решение мастера: Яндекс с серверных IP остановлен полностью —
    # закрывается вся сеть хостера (AS48347), и второй IP этого не изменил
    # (12 капч из 12 с двух адресов за 30–31.12). Яндекс собирает только ноутбук
    # (домашний IP). Выключатель — yandex.enabled: false в config.yaml; паузы и
    # метки городов в состоянии остаются как были, чтобы вернуть без потерь.
    if yandex_cfg.get("enabled", True) is False:
        targets = []
    else:
        targets = yandex_targets(cities, stamps, clock(), yandex_interval,
                                 limits, block_until)
    ran = bool(targets)
    stats = {}
    # метка времени — только городам, до которых обход дошёл: после CAPTCHA_STREAK
    # капч подряд он обрывается, остальные остаются «на ход»
    attempted = []
    if targets:
        parser_yandex.collect_cities(targets, data, log=log, stats=stats,
                                     attempted=attempted)
        for city in attempted:
            stamps[city] = clock()
        for key, value in stats.items():
            stats_total[key] = stats_total.get(key, 0) + value
        if stats.get("pages"):
            stats_total["last_ok"] = clock()
            streak = 0
        if not stats.get("pages") and stats.get("blocked"):
            # сплошная капча подряд — пауза растёт: 15 → 30 → 60 → 120 → 240 минут;
            # удачный обход обнуляет серию
            streak += 1
            base = float(yandex_cfg.get("block_minutes", YANDEX_BLOCK_MINUTES))
            minutes = min(base * (2 ** (streak - 1)), YANDEX_BLOCK_MAX_MINUTES)
            block_until = clock() + minutes * 60
            log("[ЯНДЕКС] капча на всех запросах (%d) — пауза %d минут (серия %d)" % (
                stats["blocked"], int(minutes), streak))
    if _NOTE_SINK is not None:
        # счётчики сбора — в журнал прогона на сайте (runlog)
        _NOTE_SINK.report.update(
            cian_waiting=waiting,
            fast_entered=entered_total,
            yandex={"cities": len(targets),
                    "pages": int(stats.get("pages") or 0),
                    "blocked": int(stats.get("blocked") or 0)})
    return done, {"cian_regular_last": last_regular,
                  "cian_collected_at": collected_at, "yandex": stamps,
                  "yandex_block_until": block_until, "yandex_block_streak": streak,
                  "yandex_stats": stats_total}, ran


def _beat(**kwargs):
    """«Пульс» конвейера для сайта (runlog.beat): pid, старт, идёт ли прогон.
    Ошибка записи — не повод ронять цикл."""
    if _PARENT_PID:
        kwargs.setdefault("pid", _PARENT_PID)
    try:
        runlog.beat(**kwargs)
    except Exception as e:  # noqa: BLE001 - журнал сайта второстепенен
        log("[ОШИБКА] пульс конвейера не записался: %s: %s"
            % (type(e).__name__, e))


def hot_wait(cfg, now, last_runs, plan):
    """(сколько секунд ждать до цикла, города ради которых) — ради горячего
    города, которому до опроса осталось немного. Цикл с конвертацией длится
    минуты, и цикл, начатый без горячего города незадолго до его срока,
    отодвигал опрос на свою длину (24.12.2026: 13–15 минут вместо 10)."""
    hot_cfg = cfg.get("hot") or {}
    if plan["kind"] != "day" or plan.get("hot"):
        return 0.0, []
    interval = float(hot_cfg.get("interval_minutes") or 10) * 60.0
    waits = []
    for city in hot_cfg.get("cities") or []:
        stamp = last_runs.get(city)
        if stamp is None:
            continue          # ещё не опрашивали — он и так «на ход»
        left = float(stamp) + interval - now.timestamp()
        if -30.0 <= left <= HOT_LEAD_SEC:
            waits.append((max(left, 0.0) + random.uniform(1.0, 6.0), city))
    if not waits:
        return 0.0, []
    wait = min(item[0] for item in waits)
    return wait, [city for seconds, city in waits if seconds <= wait + 6.0]


def run_cycle(cfg, root):
    """Один проход: сбор по расписанию → JSON → конвертация → очередь.
    Каждый настоящий проход — строка в журнале прогонов на сайте (runlog)."""
    start_iso = datetime.now(timezone.utc).isoformat()
    plan = cycle_plan(cfg, msk_now(), runner_get_last(root))
    wait, waiting = hot_wait(cfg, msk_now(), runner_get_last(root), plan)
    if wait:
        log("[ДЕНЬ] жду %s: до опроса %.0f с" % (", ".join(waiting), wait))
        time_mod.sleep(wait)
        plan = cycle_plan(cfg, msk_now(), runner_get_last(root))
        if plan["kind"] == "day":
            # дождались — опрашиваем вне зависимости от нового джиттера
            plan["hot"] = list(dict.fromkeys(plan["hot"] + waiting))
    pacing = plan["kind"] == "night"
    cities = plan["all"] if pacing else plan["hot"] + plan["regular"] + plan["moscow"]
    if not cities:
        return False
    # Буфер (141 МБ) читаем, только когда есть что делать. До 24.12.2026 он
    # читался в начале каждого такта — даже когда ни один город не был «на
    # ход»; на 1 ГБ это каждые 30 секунд загоняло машину в своп.
    data_path = os.path.join(root, "data", "listings.json")
    data = {"listings": {}, "owners": []}
    if os.path.exists(data_path):
        # битый файл (запись оборвана) не роняет цикл — см. jsonstore
        raw = jsonstore.load_store(data_path, log)
        if "listings" in raw:
            data = {"listings": raw["listings"], "owners": raw.get("owners", [])}
        del raw
    seen = set(data["listings"])
    # Ночной прогон идёт без разрыва: новый цикл не начинается, пока не
    # собраны города предыдущего (23.12.2026 — решение мастера; см. collect).
    if pacing:
        log("[НОЧЬ] полный прогон: %d городов (конвертация — одна на проход)"
            % len(cities))
    else:
        log("[ДЕНЬ] на ход: %s" % ", ".join(cities))

    # Журнал прогона на сайте: замечания из log() и счётчики сбора копятся в
    # runlog.Cycle, в конце — запись в журнал и «пульс» (прогон закончен).
    global _NOTE_SINK
    journal = runlog.Cycle(plan["kind"], cities, len(data["listings"]), root)
    collected, extra, yandex_ran = [], {}, False
    _NOTE_SINK = journal
    try:
        _beat(cycle=journal.record["at"], cities=cities, root=root)
        pacing_kwargs = {"pace": True} if pacing else {}
        collected, extra, yandex_ran = collect(cities, data, root, seen, cfg,
                                               plan, **pacing_kwargs)
        journal.record["after"] = len(data["listings"])
        if not collected and not yandex_ran:
            return False
        os.makedirs(os.path.dirname(data_path), exist_ok=True)
        jsonstore.dump_atomic(data_path, {"listings": data["listings"],
                                          "owners": data["owners"]})
        # Конвертер читает буфер с диска — копия цикла ему уже не нужна. На VPS
        # (890 МБ) две копии буфера не помещались в память: сайт замирал до
        # минуты на пересчёте вердиктов (10–16.12.2026).
        data = seen = None
        gc.collect()
        if run_convert(root):
            journal.record["convert"] = "ok"
            rows = queue_new_owners(DB_PATH, since_iso=start_iso,
                                    period_kind=plan["kind"])
            journal.record["queued"] = len(rows) if rows is not None else 0
        else:
            journal.record["convert"] = "fail"

        now_ts = datetime.now(timezone.utc).timestamp()
        new_last = dict(runner_get_last(root))
        # Время города — момент его опроса, а не конец цикла. Раньше метка
        # ставилась здесь, после конвертации, и горячий город ждал свой
        # интервал уже после неё: при интервале 10 минут в конфиге Одинцово
        # опрашивался раз в 20–26 минут (журнал 24.12.2026).
        collected_at = extra.pop("cian_collected_at", {})
        for c in collected:
            new_last[c] = collected_at.get(c, now_ts)
        new_last.update(extra)
        runner_set_last(root, new_last)
        return True
    except BaseException as error:
        journal.fail("%s: %s" % (type(error).__name__, error))
        raise
    finally:
        _NOTE_SINK = None
        journal.record["collected"] = list(collected)
        if journal.close() is None:
            log("[ОШИБКА] журнал прогонов на сайте не записался: %s"
                % journal.error)
        _beat(root=root)


_STATE_CACHE = {}


def _state_path(root):
    return os.environ.get("REALTOR_RUNNER_STATE",
                          os.path.join(root, "data", "runner_state.json"))


def runner_get_last(root):
    path = _state_path(root)
    if path in _STATE_CACHE:
        return dict(_STATE_CACHE[path])
    if os.path.exists(path):
        try:
            _STATE_CACHE[path] = json.load(open(path, encoding="utf-8"))
        except Exception:
            _STATE_CACHE[path] = {}
    else:
        _STATE_CACHE[path] = {}
    return dict(_STATE_CACHE[path])


def runner_set_last(root, state):
    path = _state_path(root)
    _STATE_CACHE[path] = dict(state)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    jsonstore.dump_atomic(path, state, indent=1)


def summary_metrics():
    try:
        conn = sqlite3.connect(DB_PATH)
        text = metrics.report_text(conn)
        conn.close()
        print(text)
    except Exception as e:
        log("[ОШИБКА] метрики: %s: %s" % (type(e).__name__, e))


def started(root):
    """Строка «конвейер запущен» в журнал прогонов на сайте — по ней видно
    каждый перезапуск конвейера."""
    try:
        runlog.add({"kind": "start", "text": "конвейер запущен"},
                   runlog.paths(root)[0])
    except Exception as e:  # noqa: BLE001 - журнал сайта второстепенен
        log("[ОШИБКА] журнал прогонов на сайте не записался: %s: %s"
            % (type(e).__name__, e))


def check_disk():
    """Диск — в ленту тревог сайта с порога alerts.DISK_THRESHOLD_PCT.
    Ошибка замера или ленты цикл не роняет."""
    try:
        alerts.check_disk()
    except Exception as e:  # noqa: BLE001 - лента тревог второстепенна
        log("[ОШИБКА] проверка диска: %s: %s" % (type(e).__name__, e))


def due_now(cfg, root):
    """Есть ли в этот такт работа: города «на ход» или горячий город, до
    опроса которого осталось не больше HOT_LEAD_SEC (тогда процесс цикла
    дожидается его сам). Родитель-супервизор читает состояние с диска: его
    кэш никто не обновляет — состояние пишет дочерний процесс цикла."""
    _STATE_CACHE.clear()
    last = runner_get_last(root)
    plan = cycle_plan(cfg, msk_now(), last)
    if plan["kind"] == "night":
        return bool(plan["all"])
    return bool(plan["hot"] + plan["regular"] + plan["moscow"]) or \
        bool(hot_wait(cfg, msk_now(), last, plan)[0])


def spawn_cycle(root):
    """Один цикл — в дочернем процессе; родитель только ждёт его конца.

    До 24.12.2026 циклы шли в самом раннере. После каждого в нём оставался
    ~1 ГБ освобождённых объектов буфера (141 МБ JSON → ~500 МБ в памяти), и на
    машине с 890 МБ конвертер выталкивал их в своп: следующая загрузка буфера
    минутами читала этот мусор обратно. Вечером 24.12 цикл без новых лотов
    длился 8–16 минут, Одинцово опрашивался раз в 15–23 минуты, ввод-вывод был
    занят на 98 % даже между циклами. Дочерний процесс по выходе возвращает
    память системе целиком; родитель остаётся в нескольких мегабайтах.

    Возвращает код завершения дочернего процесса: 0 — цикл прошёл или делать
    было нечего, иначе — цикл упал (запись об этом уже в журнале прогона)."""
    proc = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "цикл"], cwd=root,
        env=dict(os.environ, REALTOR_RUNNER_PARENT=str(os.getpid()),
                 PYTHONUTF8="1"))
    return proc.returncode


def run_tick(cfg, root):
    """Такт супервизора: без городов «на ход» ничего не запускаем."""
    if not due_now(cfg, root):
        return 0
    return spawn_cycle(root)


def run_in_child():
    """Тело дочернего процесса: один цикл и выход (код 1 — цикл упал)."""
    global _PARENT_PID
    try:
        _PARENT_PID = int(os.environ.get("REALTOR_RUNNER_PARENT") or 0) or None
    except ValueError:
        _PARENT_PID = None
    # Дозатор запросов к API ЦИАН — общий для всех циклов: пауза после капчи
    # не должна теряться с выходом процесса (29.12.2026).
    import parser_cian
    parser_cian.set_api_state_file(os.path.join(ROOT, "data", "cian_api_state.json"))
    try:
        run_cycle(load_config(), ROOT)
    except Exception as e:  # H2: любое падение — с контекстом в лог
        log("[ОШИБКА] цикл: %s: %s" % (type(e).__name__, e))
        return 1
    return 0


def main():
    cfg = load_config()
    log("Runner стартует; конфиг: %s" % CONFIG_PATH)
    tick = int(cfg.get("tick_seconds", 30))
    started(ROOT)
    check_disk()
    last_disk = time_mod.time()
    while True:
        _beat(root=ROOT)
        if time_mod.time() - last_disk >= DISK_CHECK_SEC:
            check_disk()
            last_disk = time_mod.time()
        try:
            code = run_tick(cfg, ROOT)
            if code:
                log("[ОШИБКА] цикл: дочерний процесс завершился с кодом %s" % code)
        except Exception as e:  # H2: любое падение — с контекстом в лог
            log("[ОШИБКА] цикл: %s: %s" % (type(e).__name__, e))
        # база в git больше не пушится (Фаза 7): listings.db в .gitignore
        time_mod.sleep(tick)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "метрики":
        summary_metrics()
    elif len(sys.argv) > 1 and sys.argv[1] == "цикл":
        sys.exit(run_in_child())
    else:
        main()
