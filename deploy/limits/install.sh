#!/usr/bin/env bash
# Лимиты сервера (блок «Диск и быстрые победы», решение мастера 17.12.2026):
# журнал systemd не больше 50 МБ, sysctl для машины с 890 МБ ОЗУ и медленным
# диском, logrotate файловых логов приложения.
#
# Вызывается из deploy/bootstrap-vps.sh при каждом деплое. Идемпотентен:
# меняет сервер, только когда установленный файл отличается от файла
# в репозитории (17.12 те же три файла были положены на сервер руками).
set -euo pipefail
cd "$(dirname "$0")/../.."          # корень репозитория

changed=0

install_if_changed() {              # $1 — файл в репозитории, $2 — место на сервере
  if sudo cmp -s "$1" "$2" 2>/dev/null; then
    echo "лимиты: $2 без изменений"
  else
    sudo install -D -m 644 "$1" "$2"
    echo "лимиты: $2 обновлён"
    changed=1
  fi
}

install_if_changed deploy/limits/journald-50-size.conf \
  /etc/systemd/journald.conf.d/50-size.conf
install_if_changed deploy/limits/sysctl-90-realtor.conf \
  /etc/sysctl.d/90-realtor.conf
install_if_changed deploy/limits/logrotate-realtor-service \
  /etc/logrotate.d/realtor-service

if [ "$changed" = 1 ]; then
  sudo systemctl restart systemd-journald
  sudo sysctl -q -p /etc/sysctl.d/90-realtor.conf
fi
