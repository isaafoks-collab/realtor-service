#!/usr/bin/env bash
# Настройка VPS (вызывается из deploy-vps.yml). Идемпотентна:
# безопасно запускать многократно — доводит сервер до рабочего состояния.
set -euo pipefail
cd /opt/realtor-service

# 1) Секреты приходят файлом /tmp/realtor.env (передаёт deploy-vps.yml).
#    Значения никогда не печатаются. Ручной запуск без этого файла секреты
#    на сервере не трогает — там уже лежит /etc/realtor/env.
if [ -f /tmp/realtor.env ]; then
  sudo mkdir -p /etc/realtor
  sudo mv /tmp/realtor.env /etc/realtor/env
  sudo chmod 600 /etc/realtor/env
fi

# 2) Изолированное окружение и зависимости. apt — только на новом сервере,
#    где venv ещё нет: обновление списков пакетов на каждом деплое стоило
#    минут на медленном диске (17.12.2026: шаг «настраиваем и запускаем» —
#    19 минут). Не поставилось — деплой красный, а не тихо без venv.
if [ ! -x venv/bin/python ]; then
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv
fi
python3 -m venv venv
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q -r requirements.txt

# 2в) Лимиты сервера (17.12.2026): журнал systemd ≤ 50 МБ, sysctl, logrotate.
#     Файлы лежат в репозитории (deploy/limits) и ставятся, только когда
#     отличаются от установленных, — сервер можно пересобрать без потери.
bash deploy/limits/install.sh

# 2б) Git: runner (root, ноomes HOME может быть не задан) коммитит базу из
# каталога деплой-юзера — без safe.directory git падает «dubious ownership».
# --system: /etc/gitconfig читается при любом HOME.
sudo git config --system --add safe.directory /opt/realtor-service || true
# Санитизация: подсовывание к ним обращений по explicit push-Basic; breaking
# символ extraheader stale-base64, откуда появился - вырезається при деплое.
git config --local --unset 'http.https://github.com/.extraheader' 2>/dev/null || true

# 3) Схема БД (идемпотентная миграция Волны 3).
./venv/bin/python db_schema.py

# 4) Постоянная работа: сервис стартует сам и сам поднимается после сбоя
#    (Автоперезапуск настроен в unit-файле). Restart, а не только enable:
#    уже работающий процесс иначе продолжает выполнять старый код из памяти.
sudo cp deploy/realtor-runner.service /etc/systemd/system/realtor-runner.service
sudo systemctl daemon-reload
sudo systemctl enable realtor-runner
sudo systemctl restart realtor-runner

# 4б) Mini App и поиск (Фаза 6/7, задача C 02.12.2026): webapp слушает только
#     127.0.0.1:8000. Наружу смотрит nginx (deploy/nginx-realtor-webapp.conf.example)
#     и терминирует HTTPS — Telegram открывает Mini App только по https.
sudo cp deploy/realtor-webapp.service /etc/systemd/system/realtor-webapp.service
sudo systemctl daemon-reload
sudo systemctl enable realtor-webapp
sudo systemctl restart realtor-webapp

# 5) Проверка на месте: сначала журнал, потом итоговый код.
# Журнал на VPS — сотни МБ на медленном диске: чтение «хвостов» через -u шло
# минутами (16.12.2026 — 12 минут из 27). Поэтому по индексу юнита и с
# пределом времени: не успело — деплой идёт дальше, журнал можно прочитать после.
sleep 10
set +e
sudo systemctl is-active realtor-runner realtor-webapp
ACTIVE=$?
echo "--- runner: последние строки работы (без секретов) ---"
sudo timeout 30 journalctl _SYSTEMD_UNIT=realtor-runner.service -n 40 --no-pager || true
echo "--- webapp: последние строки ---"
sudo timeout 30 journalctl _SYSTEMD_UNIT=realtor-webapp.service -n 15 --no-pager || true
# Живость webapp: 200 "ok" без обращения к базе. Не 200 — деплой красный.
./venv/bin/python -c "import urllib.request; print('webapp /health:', urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=10).read().decode())"
HEALTH=$?
set -e
exit $(( ACTIVE || HEALTH ))
