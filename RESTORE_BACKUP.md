# Восстановление конфигурации роутера OpenWrt AX3000T из бэкапа

Архивы лежат в C:\Users\aidar\ax3000t\backups\auto\ax3000t-config-*.tar.gz вместе с файлами контрольных сумм .sha256.

## 1. Проверка целостности перед восстановлением
Get-FileHash C:\Users\aidar\ax3000t\backups\auto\ax3000t-config-YYYY-MM-DD_HH-MM.tar.gz -Algorithm SHA256
Get-Content  C:\Users\aidar\ax3000t\backups\auto\ax3000t-config-YYYY-MM-DD_HH-MM.tar.gz.sha256
Хэши должны полностью совпадать.

## 2. Восстановление через LuCI (рекомендуется)
1. Откройте http://router.lan -> System -> Backup / Flash Firmware.
2. В разделе Restore выберите нужный .tar.gz и нажмите Upload archive.
3. После проверки списка файлов подтвердите восстановление — роутер перезагрузится (~1 минута).

## 3. Восстановление по SSH (если LuCI недоступен)
scp ax3000t-config-YYYY-MM-DD_HH-MM.tar.gz root@192.168.1.1:/tmp/backup.tar.gz
ssh root@192.168.1.1 "sysupgrade -r /tmp/backup.tar.gz && reboot"
