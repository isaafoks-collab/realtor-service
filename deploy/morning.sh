#!/usr/bin/env bash
# Утренний прогон realtor на VPS (unit realtor-morning.service, таймер 07:00 МСК):
# parse → копия базы → daily_digest → витрина. Падение разбора — сообщение
# человеку в Telegram. Сбой сводки (с сервера недоступен api.telegram.org) —
# предупреждение в журнале, прогон завершается без ошибки.
set -u
cd /opt/realtor-service
PY=/opt/realtor-service/venv/bin/python3
export PYTHONUTF8=1 PYTHONUNBUFFERED=1
# Копии базы: датированные, сжатые; старше BACKUP_KEEP_DAYS дней — удаляются.
BACKUP_DIR=/opt/realtor-service/backups
BACKUP_KEEP_DAYS=7

notify_fail() {
  # Одна попытка сообщить в Telegram; её собственная ошибка глотается.
  $PY -c "import os, daily_digest as d
d.BOT_TOKEN = os.getenv('BOT_TOKEN', '')
d.CHAT_ID = os.getenv('REALTOR_CHAT_ID', '')
d.send_fallback('[СБОЙ] утренний прогон на VPS: $1. Лог: journalctl -u realtor-morning')" || true
}

$PY orchestrator.py parse
rc=$?
if [ "$rc" -ne 0 ]; then
  notify_fail "parse rc=$rc"
  exit "$rc"
fi

# Копия базы вместо ночного коммита в git (база в git больше не хранится —
# Фаза 7). db_backup.py делает WAL-безопасную копию и restore-проверку, копия
# сжимается (база растёт, диск VPS — 10 ГБ). Не удалось — сообщение человеку,
# прогон не роняет.
# Сразу после разбора и до сводки: сводка уходит в Telegram, он с сервера
# недоступен — 03.12.2026 она уронила прогон, и копия не успела создаться.
mkdir -p "$BACKUP_DIR"
backup="$BACKUP_DIR/listings_backup_$(date +%F).sqlite"
if $PY db_backup.py listings.db "$backup" && gzip -f "$backup"; then
  echo "morning: копия базы $backup.gz"
else
  rm -f "$backup"
  notify_fail "копия базы не создалась ($backup)"
fi
find "$BACKUP_DIR" -name 'listings_backup_????-??-??.sqlite*' -mtime +"$BACKUP_KEEP_DAYS" -delete

$PY daily_digest.py
rc_digest=$?
if [ "$rc_digest" -ne 0 ]; then
  # Сводка не ушла (с сервера недоступен api.telegram.org) — предупреждение,
  # а не сбой прогона: разбор и копия сделаны, витрину не срываем. Пока
  # Telegram с сервера недоступен, юнит остаётся зелёным, а эта строка — в
  # журнале (journalctl -u realtor-morning).
  echo "morning: ПРЕДУПРЕЖДЕНИЕ — сводка не отправилась (rc=$rc_digest)"
fi

# Витрина: публикация public-страницы после успешного прогона.
# Ошибка витрины никогда не роняет утренний прогон.
bash "$PWD/deploy/publish_vitrina.sh" || true

if [ "$rc_digest" -ne 0 ]; then
  echo "morning: прогон завершён с предупреждением (сводка не отправлена)"
else
  echo "morning: прогон завершён"
fi
