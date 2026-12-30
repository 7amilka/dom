# Мой Дом — v1.4 «Дом под контролем»

Локальная веб-панель управления домашней сетью и роутером Xiaomi AX3000T (OpenWrt) на Python (**Flask + Waitress**), рассчитанная на запуск на домашнем Windows-ноутбуке без Docker, облачных сервисов и внешних CDN.

## Новое в v1.4 «Дом под контролем»

- **«Пульс дома»** (`services/home_health.py`, `GET /api/home/summary`, `static/js/home-health.js`) — компактная верхняя сводка состояния дома на вкладке «Обзор» без лишнего сетевого I/O (только кэшированные снапшоты, состояние монитора, SQLite и метаданные бэкапов; выключенный ТВ не считается проблемой; отсутствие данных честно показывается как `unknown`).
- **«Качество интернета»** (`GET /api/reports/network/series?range=24h|7d|30d`, `static/js/network-quality.js`) — отдельная вкладка с реальными замерами ping WAN, процентом успешных проверок по наблюдаемому времени, графиками Chart.js по часам, тепловой картой 7×24 (паузы сна ноутбука отмечены серым) и списком недавних инцидентов.
- **Визуальный редактор сценариев** (`GET /api/scenarios/runs/<run_id>`, `static/js/scenarios.js`) — создание, переименование, редактирование, изменение порядка шагов (▲/▼) и удаление сценариев из белого списка действий, асинхронный запуск с живым отображением статуса шагов, кнопкой «Остановить», защитой от дублей и паузой поллинга в фоне.

## Архитектура

- **`paths.py`** — единая переносимая точка разрешения путей (`PROJECT_DIR`, `HOME_ADMIN_DATA_DIR`, `HOME_ADMIN_AX3000T_DIR`, `HOME_ADMIN_ADB_EXE`).
- **`app.py`** — ядро Flask, глобальные middleware, авторизация и регистрация 7 Blueprint:
  - `routes/overview.py` — главная страница, `/api/health`, `/api/home/summary`, метрики роутера, сервисы, центр событий `/api/events`, отчёт качества `/api/reports/network` и `/api/reports/network/series`, настройки Telegram;
  - `routes/devices.py` — живой список устройств, метаданные и комнаты, история присутствия, карта сети `/api/topology`, Static DHCP;
  - `routes/network.py` — Podkop VPN, adblock-fast, Intercept-DNS, логи роутера, перезагрузка Wi-Fi и роутера;
  - `routes/backups.py` — список, запуск, скачивание и паспорт проверки бэкапов `/api/backups/verify/<filename>`;
  - `routes/television.py` — управление LG webOS TV и Samsung H-series TV;
  - `routes/diagnostics.py` — WoL, перезагрузка Джарвиса по ADB, ping/nslookup/speedtest, послойная диагностика интернета `/api/diag/internet`;
  - `routes/scenarios.py` — локальные домашние сценарии (`/api/scenarios*`, `/api/scenarios/runs/<run_id>`).
- **`services/`**:
  - `services/home_health.py` — zero-I/O агрегатор сводки «Пульс дома»;
  - `services/backup_store.py` — атомарная публикация бэкапов v2 (проверка `tarfile` + SHA-256 + `.meta.json` + `os.replace()`), межпроцессная блокировка и паспорт целостности;
  - `services/notifications.py` — SQLite-очередь `notification_outbox` с ретраями, дедупликацией, TTL и склейкой `wan_down` + `wan_up`;
  - `services/snapshots.py` — потокобезопасный кэш снапшотов с single-flight и `peek()` без I/O;
  - `services/scenarios.py` — движок локальных сценариев со строгим белым списком действий, защитой от параллельных дублей, таймаутом (`result_unknown`) и отменой.
- **`router_client.py`**, **`monitor.py`**, **`tv_control.py`** — двухпуловый SSH-клиент, фоновый монитор с замером ping WAN и детектором сна, очередь команд для ТВ.
- **Фронтенд (`static/app.js`, `static/js/home-health.js`, `static/js/network-quality.js`, `static/js/scenarios.js`)** — локальный Vanilla JS + локальные `Chart.js` и `vis-network`, строгий CSP `script-src 'self'`, без inline-`<script>`, `onclick=` и внешних CDN, адаптация под экраны 360–440px и safe-area.

## Безопасность

- Локальная работа (`localhost:8090` и LAN с фильтрацией Windows Firewall).
- PBKDF2-HMAC-SHA256 (200 000 итераций), подписанные `HttpOnly` + `SameSite=Lax` cookie, серверный отзыв сессий в SQLite, rate limiting на `/login`, двойная CSRF-защита.
- Строгий CSP `script-src 'self'`, SSH по ключу Ed25519 с `paramiko.RejectPolicy()`, редактирование логов через `SecretMaskFilter`.

## Разработка и тестирование

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -v
python -m pytest -W error::ResourceWarning
ruff check .
```
