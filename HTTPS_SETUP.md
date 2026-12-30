# Локальный HTTPS для iPhone и MacBook (опционально)

По умолчанию панель работает по http://laptop.lan:8090 внутри домашней сети.
Если вы хотите шифровать пароли и cookie в Wi-Fi (с автоматическим флагом Secure на cookie):

1. Установите mkcert и caddy (например, через: winget install FiloSottile.mkcert CaddyServer.Caddy).
2. Создайте локальный CA и сертификат для laptop.lan:
   mkcert -install
   mkdir C:\Users\aidar\home-admin\certs
   mkcert -cert-file C:\Users\aidar\home-admin\certs\laptop.lan.pem -key-file C:\Users\aidar\home-admin\certs\laptop.lan-key.pem laptop.lan localhost 127.0.0.1
3. Скопируйте Caddyfile.example в Caddyfile и запустите:
   caddy run --config C:\Users\aidar\home-admin\Caddyfile
4. Установите корневой сертификат mkcert (путь покажет mkcert -CAROOT) на iPhone и MacBook, чтобы Safari доверял https://laptop.lan:8443.
