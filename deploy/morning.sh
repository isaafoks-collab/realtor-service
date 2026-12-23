#!/usr/bin/env bash
# Утренний прогон realtor на VPS (unit realtor-morning.service, таймер 07:00 МСК):
# копия базы → daily_digest → витрина. Разбор (parse) — только если конвейер
# realtor-runner не работает: иначе сбор идёт в нём, круглосуточно. Падение
# разбора — тревога в ленту на сайте (alerts.py, страница /status). Сбой
# сводки — предупреждение в журнале, прогон завершается без ошибки. Telegram
# не используется (09.12.2026).
set -u
cd /opt/realtor-service
PY=/opt/realtor-service/venv/bin/python3
export PYTHONUTF8=1 PYTHONUNBUFFERED=1

# Один утренний прогон в каждый момент (23.12.2026): таймер и ручной запуск
# не должны работать одновременно — иначе два прогона пишут одну витрину и
# одну копию базы. Замок на файле; занят — этот запуск молча уходит (не сбой).
mkdir -p /opt/realtor-service/data
exec 9>/opt/realtor-service/data/.morning.lock
if ! flock -n 9; then
  echo "morning: предыдущий прогон ещё идёт — этот запуск пропущен"
  exit 0
fi

# Копии базы: датированные, сжатые; старше BACKUP_KEEP_DAYS дней — удаляются.
BACKUP_DIR=/opt/realtor-service/backups
BACKUP_KEEP_DAYS=7

notify_fail() {
  # Одна попытка записать тревогу в ленту сайта; её собственная ошибка глотается.
  MORNING_MSG="$1" $PY -c "import os, alerts
alerts.add('[СБОЙ] утренний прогон на VPS: ' + os.environ['MORNING_MSG'] + '. Лог: journalctl -u realtor-morning', source='morning')" || true
}

# Журнал прогонов на сайте (runlog.py, страница /status): чем кончился
# утренний прогон — строка рядом с прогонами конвейера. В текст — только
# итоги шагов: вывод витрины может нести адрес удалённого репозитория.
MORNING_T0=$SECONDS
MORNING_PARSE="сделан"
MORNING_BACKUP="ок"
MORNING_DIGEST="ок"
runlog_morning() {
  # $1 = 1 — прогон прошёл, 0 — был сбой; $2 — как прошли шаги
  MORNING_OK="$1" MORNING_DUR=$((SECONDS - MORNING_T0)) MORNING_STEPS="$2" $PY -c "import os, runlog
runlog.add({'kind': 'morning', 'ok': os.environ['MORNING_OK'] == '1',
            'dur_s': int(os.environ['MORNING_DUR']), 'text': os.environ['MORNING_STEPS']})" || true
}

# Разбор — только когда конвейера нет. С 10.12.2026 сбор идёт круглосуточно в
# realtor-runner, и второй сбор здесь только мешал: оба писали один буфер
# data/listings.json (10.12 буфер оказался нечитаемым, прогон пал до копии
# базы), а лимит запросов ЦИАН и Яндекса тратился впустую.
if systemctl is-active --quiet realtor-runner; then
  echo "morning: разбор делает конвейер (realtor-runner) — шаг пропущен"
  MORNING_PARSE="пропущен (собирает конвейер)"
else
  $PY orchestrator.py parse
  rc=$?
  if [ "$rc" -ne 0 ]; then
    notify_fail "parse rc=$rc"
    runlog_morning 0 "разбор: сбой (rc=$rc)"
    exit "$rc"
  fi
fi

# Копия базы вместо ночного коммита в git (база в git больше не хранится —
# Фаза 7). db_backup.py делает WAL-безопасную копию и restore-проверку, копия
# сжимается (база растёт, диск VPS — 10 ГБ). Не удалось — тревога в ленту
# сайта, прогон не роняет.
# Сразу после разбора и до сводки: 03.12.2026 сводка уронила прогон, и копия
# не успела создаться.
mkdir -p "$BACKUP_DIR"
backup="$BACKUP_DIR/listings_backup_$(date +%F).sqlite"
if $PY db_backup.py listings.db "$backup" && gzip -f "$backup"; then
  echo "morning: копия базы $backup.gz"
else
  rm -f "$backup"
  notify_fail "копия базы не создалась ($backup)"
  MORNING_BACKUP="не создалась"
fi
find "$BACKUP_DIR" -name 'listings_backup_????-??-??.sqlite*' -mtime +"$BACKUP_KEEP_DAYS" -delete

# Диск: с порога alerts.DISK_THRESHOLD_PCT процентов занятого — предупреждение
# в ленту тревог сайта (та же проверка, что у конвейера раз в час).
$PY -c "import alerts; alerts.check_disk()" || true

$PY daily_digest.py
rc_digest=$?
if [ "$rc_digest" -ne 0 ]; then
  # Сводка не записалась (диск, права) — предупреждение, а не сбой прогона:
  # разбор и копия сделаны, витрину не срываем. Юнит остаётся зелёным, эта
  # строка — в журнале (journalctl -u realtor-morning), а причина — в ленте
  # тревог на сайте.
  echo "morning: ПРЕДУПРЕЖДЕНИЕ — сводка не записалась (rc=$rc_digest)"
  MORNING_DIGEST="не записалась (rc=$rc_digest)"
fi

# Витрина: публикация public-страницы после успешного прогона.
# Ошибка витрины никогда не роняет утренний прогон.
MORNING_VITRINA="не опубликовалась"
vitrina_out=$(bash "$PWD/deploy/publish_vitrina.sh" 2>&1 || true)
echo "$vitrina_out"
case "$vitrina_out" in
  *"vitrina: опубликовано"*|*"vitrina: без изменений"*) MORNING_VITRINA="ок";;
esac

runlog_morning "$([ "$MORNING_BACKUP" = "ок" ] && echo 1 || echo 0)" \
  "разбор: $MORNING_PARSE; копия базы: $MORNING_BACKUP; сводка: $MORNING_DIGEST; витрина: $MORNING_VITRINA"

if [ "$rc_digest" -ne 0 ]; then
  echo "morning: прогон завершён с предупреждением (сводка не записана)"
else
  echo "morning: прогон завершён"
fi
