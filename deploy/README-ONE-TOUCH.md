# ONE-TOUCH деплой realtor-service на VPS (5 шагов)

Сервер: UltraVDS u527081, 178.22.24.39, Ubuntu, root. Всё работает по расписанию
(systemd timer 07:00 МСК ежедневно) — ноутбук держать включённым не нужно.
Второй IP — 185.237.186.68: с него ходят только парсеры ЦИАН и Яндекса
(раздел «Второй IP» в конце; сайт, SSH и деплой остаются на 178.22.24.39).

## Шаги человека

1. Скопируй на сервер два файла любым удобным способом (scp/панель/ссылка):
   - deploy/install.sh (этот пакет)
   - deploy/env.template — заполненный

   Проще всего (после установки SSH-ключа слоном):
   scp deploy/install.sh root@178.22.24.39:/root/
   scp deploy/env.template root@178.22.24.39:/tmp/realtor.env

2. На сервере заполни секреты (один раз):
   nano /tmp/realtor.env
   - BOT_TOKEN — токен realtor-бота (из токены.txt локально)
   - BOT_TOKEN_OWNERS — токен owners-бота (на VPS не используется, но пусть будет)
   - REALTOR_CHAT_ID — чат риэлтора
   - GITHUB_REPO_TOKEN — токен с доступом на чтение private-репо (для клона и пуша базы)

3. Запусти ONE-TOUCH скрипт:
   bash /root/install.sh
   Он сам поставит пакеты, склонирует репо (по токену), сделает venv,
   перенесёт секреты в /etc/realtor/env (600, /tmp-копия затирается),
   включит таймер и СРАЗУ запустит первый прогон.

4. Проверь глазами первый прогон:
   journalctl _SYSTEMD_UNIT=realtor-morning.service -n 60 --no-pager
   - «morning: разбор делает конвейер (realtor-runner) — шаг пропущен» —
     сбор идёт круглосуточно в конвейере, прогон идёт дальше;
   - «morning: копия базы …» и «morning: прогон завершён» — копия, сводка
     на сайт (`data/digest.json`) и витрина сделаны.

5. Ответь слону в чат «deploys» (или в очередь most/ochered-komand.txt).
   Дальше слон сам: возьмёт деплой под контроль, поставит SSH-ключ,
   включит ежедневные контрольные проверки и скажет «ПРОЕКТ ГОТОВ» после
   трёх зелёных утренних прогонов подряд.

## Что если что-то упало

- Тревога «[СБОЙ] утренний прогон на VPS» — в ленту тревог сайта
  (`alerts.py` → `data/alerts.json`) и в журнал юнита. Telegram не
  используется с 09.12.2026.
- Диагностика: journalctl _SYSTEMD_UNIT=realtor-morning.service -n 100 --no-pager
  (чтение с `-u … --since` на диске VPS идёт минутами)
- Повторный прогон руками: systemctl start realtor-morning.service

## Журнал прогонов на сайте (с 16.12.2026)

Вместо чтения журнала по SSH — страница https://techspendaudit.com/status:
каждый прогон конвейера и утренний прогон строкой (города, длительность,
новые лоты, замечания), состояние конвейера, возраст копии базы, лента
тревог и сводка собственников за сутки. Страница открыта по коду доступа
(тот же, что в Mini App: секрет `FREE_CODE`). Без кода отвечает открытый
`/api/status` — только числа и время: состояние конвейера, последний прогон,
итоги за сутки, возраст копии. В шапке витрины — строка «Тревог за сутки …».
Данные: `data/run_log.json` (журнал), `data/runner_live.json` (пульс
конвейера — pid, идёт ли прогон).

## Память (1 ГБ → 2 ГБ)

- unit ограничен MemoryHigh=700M / MemoryMax=850M — OOM-киллер не тронет чужое.
- Если ловим OOM — слон уменьшит объём городов в прогоне (решение фиксируется в журнале).
- 30.12.2026: хостер включил 2 ГБ (Hyper-V Dynamic Memory, `hv_balloon: Max.
  dynamic memory size: 2048 MB`); в системе видно текущую выдачу — 1,5–2 ГБ
  (`free -h`: 1,5 GiB в 10:36 МСК, все 16 блоков памяти online).

## Обновление до версий Фаз 2–6 (подготовлено 02.12.2026)

Деплой разрешён мастером 02.12.2026 (задача C); бэкап на сервере сделан
(`data/listings_backup_predeploy_0212.sqlite`, restore-проверка OK).

**Перед push.** `deploy-vps` срабатывает от push в `main` (список путей в
`.github/workflows/deploy-vps.yml`). Коммиты F2–F7 задели `bot.py`,
`db_schema.py`, `json_to_db.py`, `runner.py`, `deploy/` — первый же push
запустит деплой на сервер.

**Вход на сервер — только по ключу.** Workflow берёт приватный ключ из секрета
`VPS_SSH_KEY` (отдельная пара только для деплоя); её публичная половина лежит
на сервере в `/root/.ssh/authorized_keys`. Парольный вход больше не
используется: все его запуски падали на «Permission denied». Смена ключа:
новая пара → публичная половина на сервер → `gh secret set VPS_SSH_KEY`.

**Что изменено в самом деплое (безопасность данных на сервере):**
- `rsync --delete` теперь не трогает `listings.db-wal` и `listings.db-shm`
  (раньше удалял их — риск потери транзакций WAL), `access.db` (вечный
  доступ из бота; в репозитории лежал пустой и затирал серверный),
  `access_log.txt`, `warm_leads.db*`, `venv/`, `backups/`.
- `access.db` убран из git (`git rm --cached`), в `.gitignore` он уже был.
- В список триггеров добавлены файлы Фаз 2–6 (`owner_classifier.py`,
  `owner_rules.json`, `mark_call.py`, `miniapp.py`, `webapp.py`, `sources/**`…).

**Предполётная проверка (локально, без сети и сервера):**

    python deploy/preflight.py

Проверяет импорты, идемпотентность схемы, правила, отсутствие токенов и баз
в git, защиту `rsync`, запуск `webapp` на пустой базе, CLI из корня — и
печатает чек-лист того, что может сделать только мастер.

**Что делает сам деплой.** `bootstrap-vps.sh` применяет схему
(`db_schema.py`: появятся `call_log`, колонки инцидентов `source_health`),
перезапускает `realtor-runner` (иначе процесс продолжает старый код из
памяти) и ставит `realtor-webapp.service` — Mini App и поиск на
127.0.0.1:8000. Если webapp не отвечает `/health`, деплой заканчивается
ошибкой. Пересчёт вердиктов и обогащение пойдут первым же прогоном
`json_to_db` (runner и утренний таймер). Ручных шагов с базой нет.

**Mini App в Telegram** — наружу пока не открыт: webapp слушает только
localhost. Нужны nginx (черновик `deploy/nginx-realtor-webapp.conf.example`)
и HTTPS-адрес — домен и сертификат за мастером. Код доступа: секрет GitHub
`FREE_CODE`; каждый деплой пишет его в `/etc/realtor/env` (правка файла на
сервере не живёт — её затирает следующий деплой). Кода «по умолчанию» в
исходниках нет: пустой секрет = вход по коду закрыт и в боте, и в Mini App.
Смена кода: `gh secret set FREE_CODE` → push → на ноутбуке та же строка
`FREE_CODE=…` в `токены.txt` → перезапуск ботов.

**Workflows по расписанию.** `site-check` (каждые 30 минут, без секретов)
ходит на `https://techspendaudit.com`: живость, база и свежесть данных
(`/healthz`, порог 3 часа), выдача `/api/search`, страница `/app`, переход
с HTTP на HTTPS. Красный прогон — письмо от GitHub владельцу. `daily-parse`
и `watchdog-db` удалены 03.12.2026 (краснели всегда: ЦИАН отдаёт пустоту
адресам GitHub, базы в git нет). `vps-diag` — ручной, вход по ключу
`VPS_SSH_KEY`.

**Бот собственников на сервере.** Заготовка `deploy/realtor-owners.service`
(роль `owners`) лежит в репозитории, но деплой её не ставит: с VPS
`api.telegram.org` недоступен (03.12.2026), бот принимает сообщения только
на ноутбуке — `start_owners.bat` (он же задаёт роль). Порядок переноса —
в комментарии к unit-файлу.

**Журналы без секретов.** `runner.py` и `daily_digest.py` пропускают каждую
строку журнала через `redact.py`: токен в адресе запроса заменяется на
`<скрыт>`. До 03.12.2026 сбой сводки печатал в `journalctl` адрес Telegram
с токеном бота — старые строки уходят с вакуумом журнала.

**Проверить после деплоя:**

    ls -la /opt/realtor-service/listings.db*       # база на месте
    systemctl is-active realtor-runner realtor-webapp
    curl -s http://127.0.0.1:8000/health            # ok
    journalctl -u realtor-runner -n 60 --no-pager   # строка «verdict: проверено=…»
    journalctl -u realtor-morning -n 60 --no-pager  # «[СВОДКА] отправлено: N лотов»

**Откат.** `git revert` коммитов F2–F7 и повторный push; база совместима
снизу вверх (новые таблицы и колонки старому коду не мешают). Перед первым
деплоем — бэкап на сервере: `python db_backup.py listings.db data/listings_backup.sqlite`.

**Домен и HTTPS: techspendaudit.com.** DNS у Рег.ру (`ns1.reg.ru`). До
02.12.2026 домен смотрел на GitHub Pages — там витрина из ветки `gh-pages`
(её и дальше публикует `deploy/publish_vitrina.sh`). Схема адресов:
`https://techspendaudit.com/app` — Mini App, `/` — поиск, `/api/search` — API,
`/health` — живость. Порядок:

1. A-запись домена → `178.22.24.39` (панель Рег.ру, руками); дождаться
   `nslookup techspendaudit.com`.
2. На сервере — сайт пока только по HTTP (так certbot проходит проверку):

       apt-get install -y nginx certbot python3-certbot-nginx
       mkdir -p /var/www/letsencrypt
       cp /opt/realtor-service/deploy/nginx-techspendaudit.com.conf /etc/nginx/sites-available/techspendaudit.com
       ln -sf /etc/nginx/sites-available/techspendaudit.com /etc/nginx/sites-enabled/techspendaudit.com
       rm -f /etc/nginx/sites-enabled/default
       nginx -t && systemctl reload nginx

   Копия, не симлинк: certbot дописывает сертификат прямо в файл, и деплой
   не должен его затирать.
3. Сертификат (бесплатный), только на главное имя:
   `certbot --nginx -d techspendaudit.com --redirect
   -n --agree-tos --register-unsafely-without-email`; продлевается сам
   (`certbot renew` по таймеру). Выпущен 02.12.2026 (действует до 03.03.2027).
   `www` мастер не использует: сертификат на него не нужен, DNS для `www`
   не трогать (решение мастера 03.12.2026).
4. Проверка: `curl -s https://techspendaudit.com/health` → `ok`.
5. Кнопка меню бота → `https://techspendaudit.com/app`.

**Если workflow недоступен** (отключён или секреты входа не работают) — тот же
код выкладывается с ноутбука по ключу: только отслеживаемые файлы, без
удаления; база, `venv/`, `data/` и секреты на сервере не трогаются.

    git archive --format=tar HEAD | ssh root@178.22.24.39 'tar -xf - -C /opt/realtor-service'
    ssh root@178.22.24.39 'bash /opt/realtor-service/deploy/bootstrap-vps.sh'

## Второй IP (30.12.2026)

Основной адрес 178.22.24.39 с 25–29.12 закрыт в ЦИАНе и Яндексе (перегруз
после скоростных деплоев 24.12; запись 30.12 в `.state/phase_log.md`). Второй
адрес 185.237.186.68 выдал хостер — с него ходят только парсеры ЦИАН и Яндекса.

- Сайт (nginx), SSH и деплой остаются на 178.22.24.39; DNS (Рег.ру) не менялся.
- Парсеры берут адрес из `REALTOR_EGRESS_IP` в `/etc/realtor/env` (эту строку
  приносит каждый деплой — `deploy-vps.yml`) и привязываются к нему
  (`httpclient.session`, `CurlOpt.INTERFACE`). Адреса нет на интерфейсе —
  запросы уходят с основного, как раньше. Росреестр ходит с основного адреса;
  ноутбук переменной не имеет и ходит с домашнего адреса.
- Поднять адрес на сервере (DHCP на eth0 этого не делает):

      ip addr add 185.237.186.68/32 dev eth0

  и добавить в `/etc/netplan/00-installer-config.yaml`, чтобы пережить
  перезагрузку (проверка синтаксиса — `netplan generate`):

      ethernets:
        eth0:
          addresses: [185.237.186.68/32]
          dhcp4: true
          dhcp6: true
          match:
            macaddress: <MAC сервера>
          set-name: eth0

- Проверка: `ip -4 -o addr show eth0` и
  `curl --interface 185.237.186.68 -s https://api.ipify.org`.
