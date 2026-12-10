# -*- coding: utf-8 -*-
"""data/listings.json — буфер парсеров: надёжное чтение и запись.

03.12.2026: деплой перезапустил realtor-runner посреди json.dump — файл
остался обрезанным, и каждый цикл падал на JSONDecodeError. Теперь:
  * dump_atomic — запись во временный файл и rename: на месте всегда либо
    прежний файл, либо новый целиком;
  * load_store — битый файл не роняет работу: целые записи из него спасаются,
    обрывок откладывается рядом (.corrupt-<время>); не спаслось ничего —
    начинаем с пустого буфера.

10.12.2026: временное имя было одно на всех, и два писателя, закончившие
запись одновременно (конвейер и утренний прогон), писали в один файл —
на месте оказывался нечитаемый буфер. Теперь временный файл — свой у
каждого писателя.
"""
import itertools
import json
import os
import pathlib
import time

EMPTY = {"listings": {}, "owners": []}
# запись буфера занимает секунды; временный файл старше — писателя убили
# посреди записи (перезапуск деплоя), на диске VPS такой обрывок стоит 100 МБ
STALE_SEC = 600

_SEQ = itertools.count()


def _drop_stale_tmp(path):
    """Убирает временные файлы, которые никто не дописывает: прежнее общее
    имя (<файл>.tmp — его больше никто не пишет) и файлы старше STALE_SEC.
    Файл живого писателя не трогается."""
    folder = os.path.dirname(os.path.abspath(path))
    prefix = os.path.basename(path) + "."
    try:
        names = os.listdir(folder)
    except OSError:
        return
    now = time.time()
    for name in names:
        if not name.endswith(".tmp") or not name.startswith(prefix):
            continue
        full = os.path.join(folder, name)
        try:
            if name == prefix + "tmp" or now - os.path.getmtime(full) > STALE_SEC:
                os.remove(full)
        except OSError:
            pass  # уже убран другим писателем


def dump_atomic(path, obj, indent=None):
    """Запись во временный файл и rename: на месте всегда либо прежний
    файл, либо новый целиком. Временный файл — свой у каждого писателя
    (<файл>.<pid>.<номер>.tmp), поэтому одновременные писатели не портят
    друг другу файл: остаётся целиком тот, что закончил последним."""
    _drop_stale_tmp(path)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), next(_SEQ))
    try:
        with pathlib.Path(tmp).open("w", encoding="utf-8") as handle:
            json.dump(obj, handle, ensure_ascii=False, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def salvage(path):
    """Целые записи из обрезанного хранилища -> dict «id: запись». Идём по
    парам «ключ: значение» объекта listings, пока они разбираются."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return {}
    start = text.find('"listings"')
    if start < 0:
        return {}
    pos = text.find("{", text.find(":", start))
    if pos < 0:
        return {}
    pos += 1
    decoder = json.JSONDecoder()
    saved = {}
    size = len(text)
    while True:
        while pos < size and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= size or text[pos] != '"':
            break
        try:
            key, pos = decoder.raw_decode(text, pos)
            while pos < size and text[pos] in " \t\r\n:":
                pos += 1
            value, pos = decoder.raw_decode(text, pos)
        except ValueError:
            break           # обрыв посреди записи
        saved[key] = value
    return saved


def load_store(path, log=None):
    """Хранилище -> dict ({"listings": ..., "owners": ...}); файла нет ->
    пустое. Битый файл спасается и перезаписывается, обрывок остаётся
    рядом. Ничего не спаслось — пустое хранилище."""
    if not os.path.exists(path):
        return {"listings": {}, "owners": []}
    with open(path, encoding="utf-8") as handle:
        try:
            return json.load(handle)
        except ValueError:
            pass
    saved = salvage(path)
    corrupt = "%s.corrupt-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    os.replace(path, corrupt)
    store = {"listings": saved, "owners": []}
    dump_atomic(path, store)
    if log:
        log("[АВАРИЯ] %s был битым (запись оборвана): спасено записей %d, "
            "обрывок отложен как %s" % (path, len(saved), os.path.basename(corrupt)))
    return store
