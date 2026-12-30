# Мой Дом

Локальная веб-панель управления домашней сетью и умными устройствами для Windows (**Python / Flask + Waitress**), без Docker и сторонних облаков.

## Основные возможности
- **Мониторинг OpenWrt-роутера (Xiaomi AX3000T):** CPU, ОЗУ, флеш-память, скорость WAN (`КиБ/с`), графики, логи и `/api/health`.
- **Выборочный VPN и DNS:** управление **Podkop (`sing-box`)**, проверка маршрута домена («VPN или напрямую»), управление **adblock-fast** и **Intercept-DNS**.
- **Устройства и карта сети:** интерактивная топология (`vis-network`), определение производителей (OUI) и приватных MAC, история онлайна в SQLite (`WAL`), пометки `known`/заметки/иконки, статический DHCP и `.lan`-имена.
- **Сервисы и пульты ТВ:** плитки домашних сервисов, управление **LG webOS** (`aiowebostv`) и **Samsung Smart TV** (`samsungtvws`).
- **Диагностика, бэкапы и уведомления:** `ping`, `nslookup`, Speedtest с историей, Wake-on-LAN, автоматические бэкапы роутера `.tar.gz` + `.sha256`, уведомления в Telegram.

## Безопасность
- Авторизация с `PBKDF2-HMAC-SHA256` (200 000 итераций), лимит входа (5/5 мин), выход со всех устройств, постоянный отзыв сессий в SQLite (`fail-closed`).
- HMAC CSRF, проверка `Origin`/`Referer` + `Sec-Fetch-Site: same-origin`, `Referrer-Policy: same-origin`, строгий CSP `script-src 'self'` (без `onclick` и inline-скриптов).
- SSH к роутеру по ключу **Ed25519** (`router_ed25519`) с закреплённым ключом хоста (`router_known_hosts` + `RejectPolicy`), без паролей в коде.
- Маскировка секретов в логах и traceback; локальные адреса вынесены в `devices.json` (пример — `devices.example.json`).

## Запуск и тесты
```powershell
pip install -r requirements.txt
pip install -r requirements-dev.txt
python -m pytest -v
```
Фоновый запуск на Windows: `start_panel.pyw`, остановка: `stop_panel.cmd`, ограничение порта `8090` домашней подсетью (от администратора): `fix_firewall.cmd`.

## Тестирование
Набор включает **62 автоматических `pytest`-теста** (`test_auth.py`, `test_security.py`, `test_polish.py`, `test_api_mocked.py`, `test_monitor_db.py`, `test_parsers.py`, `test_ssh_commands.py`), полностью изолированных от рабочего `server.log`.
