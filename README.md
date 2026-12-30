# Мой Дом (v1.3)

Локальная веб-панель управления домашней сетью и роутером Xiaomi AX3000T (OpenWrt) на Python (**Flask + Waitress**), рассчитанная на запуск на домашнем Windows-ноутбуке без Docker и обязательных облачных сервисов.

## Архитектура

- **`paths.py`** — единая переносимая точка разрешения путей (`PROJECT_DIR`, `HOME_ADMIN_DATA_DIR`, `HOME_ADMIN_AX3000T_DIR`, `HOME_ADMIN_ADB_EXE`). Код и тесты не привязаны к конкретному пути пользователя или рабочему каталогу.
- **`app.py`** — ядро Flask, глобальные middleware (`before_request`, `after_request`, обработчики ошибок), авторизация и регистрация 7 Blueprint:
  - `routes/overview.py` — главная страница, `/api/health`, метрики роутера, сервисы, центр событий `/api/events`, отчёт качества `/api/reports/network`, настройки Telegram;
  - `routes/devices.py` — живой список устройств, метаданные и комнаты (`room`, `pos_x`, `pos_y`, `pinned`), история присутствия, карта сети `/api/topology`, Static DHCP;
  - `routes/network.py` — Podkop VPN, adblock-fast, Intercept-DNS, логи роутера, перезагрузка Wi-Fi и роутера;
  - `routes/backups.py` — список, запуск, скачивание и паспорт проверки бэкапов `/api/backups/verify/<filename>`;
  - `routes/television.py` — управление LG webOS TV и Samsung H-series TV;
  - `routes/diagnostics.py` — WoL, перезагрузка Джарвиса по ADB, ping/nslookup/speedtest, послойная диагностика интернета `/api/diag/internet`;
  - `routes/scenarios.py` — локальные домашние сценарии (`/api/scenarios*`).
- **`services/`**:
  - `services/backup_store.py` — атомарная публикация бэкапов (`.tmp` → проверка `tarfile` → SHA-256 → `.meta.json` → `os.replace()`), межпроцессная блокировка `.backup.lock`, ротация только после публикации, паспорт целостности;
  - `services/notifications.py` — SQLite-очередь `notification_outbox` с фоновой доставкой, ретраями, дедупликацией, TTL и склейкой `wan_down` + `wan_up`;
  - `services/snapshots.py` — общий потокобезопасный кэш снапшотов с single-flight склейкой конкурентных запросов и `stale`-фолбэком;
  - `services/scenarios.py` — движок локальных сценариев со строгим белым списком действий, таймаутом на шаг и отменой запуска.
- **`router_client.py`** — двухпуловый SSH-клиент (`fast` / `slow`) с политиками повтора (`read`, `idempotent`, `write`, `none`), общим дедлайном по `time.monotonic()` и метриками в `/api/health`.
- **`monitor.py`** — фоновый монитор с явным жизненным циклом (`start_monitor` / `stop_monitor`), защитой от дрейфа, детектором пробуждения после сна (`SLEEP_GAP_THRESHOLD_SEC`) и записью событий/качества сети.
- **`tv_control.py`** — ограниченная последовательная очередь команд (до 5 в очереди) на каждый ТВ и структурированные состояния (`off`, `connecting`, `ready`, `awaiting_confirmation`, `no_response`, `pairing_required`).

## Безопасность

- Локальная работа (`localhost:8090` и LAN `laptop.lan:8090` с фильтрацией Windows Firewall).
- Парольная авторизация на PBKDF2-HMAC-SHA256 (200 000 итераций), подписанные `HttpOnly` + `SameSite=Lax` cookie, серверный отзыв сессий в SQLite с fail-closed проверкой, rate limiting на `/login`.
- Защита от CSRF: двойная проверка `X-CSRF-Token` + `Origin` / `Referer` / `Sec-Fetch-Site`, строгий `Referrer-Policy: same-origin`.
- Строгий CSP: `script-src 'self'` — в шаблонах нет inline-`<script>` и нет `onclick=`.
- SSH к роутеру исключительно по ключу **Ed25519** (`router_ed25519`) с `paramiko.RejectPolicy()` и закреплённым `router_known_hosts`.
- Редактирование логов через `SecretMaskFilter` (включая трассировки исключений).

## Схема SQLite (`history.db`, `PRAGMA user_version = 5`)

- `devices_history` — история устройств, заметки, иконки, комнаты и закреплённые координаты на карте;
- `presence_events` — журнал переходов онлайн/офлайн;
- `revoked_sessions` — отозванные сессии;
- `notification_outbox` — надёжная очередь уведомлений Telegram;
- `system_events` — локальный центр событий (WAN, Podkop, новые устройства, бэкапы, сценарии, сон);
- `network_quality_hourly` — почасовая статистика доступности (паузы сна учитываются отдельно от реальных сбоев WAN);
- `scenarios` и `scenario_runs` — определения сценариев и журнал их запусков.

## Фронтенд

- Управляемый поллинг (`pollManager`): один активный запрос на ключ, отмена через `AbortController` при переключении вкладок, пауза при `document.hidden`, экспоненциальный бэкофф и индикатор актуальности данных.
- Неразрушающее обновление карты `vis-network` через постоянные `vis.DataSet` (сохраняется масштаб, позиция и выбранный узел) с сохранением координат при перетаскивании.
- Пульт ТВ для управления одной рукой с Pointer Events (`touch-action: manipulation`) и безопасной остановкой повтора.

## Разработка и тестирование

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -v
python -m pytest -W error::ResourceWarning
ruff check .
```
