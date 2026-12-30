import asyncio
import json
import os
import logging
import socket
import threading

from common import BASE_DIR, load_devices_config, write_json_atomic

TV_CONFIG_FILE = os.path.join(BASE_DIR, "tv_config.json")
_tv_lock = threading.RLock()
logger = logging.getLogger("home_admin.tv")


def _lg_cfg():
    return load_devices_config().get("lg", {})


def _samsung_cfg():
    return load_devices_config().get("samsung", {})


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _resolve_lg_ip():
    ips = [ip for ip in (_lg_cfg().get("ips") or []) if ip]
    for ip in ips:
        if _tcp_open(ip, 3000, 0.7) or _tcp_open(ip, 3001, 0.7):
            return ip
    return ips[0] if ips else ""


def _resolve_samsung_ip():
    ips = [ip for ip in (_samsung_cfg().get("ips") or []) if ip]
    for ip in ips:
        if any(_tcp_open(ip, p, 0.25) for p in (8001, 8002, 8000)):
            return ip
    return ips[0] if ips else ""


def _load_tv_config():
    if not os.path.exists(TV_CONFIG_FILE):
        return {}
    try:
        with open(TV_CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_tv_config(cfg: dict):
    with _tv_lock:
        write_json_atomic(TV_CONFIG_FILE, cfg)


def _lan_broadcast() -> str:
    router_ip = (load_devices_config().get("router", {}).get("ip") or "").strip()
    parts = router_ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.{parts[2]}.255"
    return "255.255.255.255"


def send_wol(mac: str):
    mac_bytes = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    packet = b"\xff" * 6 + mac_bytes * 16
    bcast = _lan_broadcast()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if bcast != "255.255.255.255":
            s.sendto(packet, (bcast, 9))
        s.sendto(packet, ("255.255.255.255", 9))


# ---------------- LG WEBOS ----------------

def lg_status():
    cfg = _load_tv_config()
    paired = bool(cfg.get("lg_client_key"))
    ip = _resolve_lg_ip()
    mac = _lg_cfg().get("mac", "")
    online = bool(ip) and (_tcp_open(ip, 3000, 0.8) or _tcp_open(ip, 3001, 0.8))
    return {
        "ip": ip,
        "mac": mac,
        "online": online,
        "paired": paired,
        "message": (
            "Телевизор LG в сети"
            if online
            else "Телевизор LG сейчас выключен — включите его или нажмите WoL"
        ),
    }


def _run_lg_coro(coro_fn, timeout=8):
    async def runner():
        from aiowebostv import WebOsClient
        cfg = _load_tv_config()
        key = cfg.get("lg_client_key")
        client = WebOsClient(_resolve_lg_ip(), client_key=key)
        await asyncio.wait_for(client.connect(), timeout=timeout)
        try:
            if client.client_key and client.client_key != key:
                cfg["lg_client_key"] = client.client_key
                _save_tv_config(cfg)
            return await asyncio.wait_for(coro_fn(client), timeout=timeout)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    return asyncio.run(runner())


def lg_pair():
    st = lg_status()
    if not st["online"]:
        return False, "Телевизор LG сейчас выключен — включите его или нажмите WoL"
    try:
        async def _noop(client):
            return bool(client.client_key)

        ok = _run_lg_coro(_noop, timeout=45)
        if ok:
            return True, "Сопряжение с LG webOS выполнено, ключ сохранён"
        return False, "Подтвердите запрос сопряжения на экране телевизора LG"
    except Exception as e:
        logger.warning("LG TV pair failed: %s", e)
        return False, "Не удалось выполнить сопряжение с LG TV. Подробности записаны в server.log."


def lg_command(action: str, payload: dict = None):
    payload = payload or {}
    if action == "wol":
        mac = _lg_cfg().get("mac", "")
        send_wol(mac)
        return True, {"message": f"Wake-on-LAN отправлен на LG TV ({mac})"}

    st = lg_status()
    if not st["online"]:
        return False, {"error": "Телевизор LG сейчас выключен — включите его или нажмите WoL"}
    if not st["paired"]:
        return False, {"error": "Сначала нажмите «🔗 Сопряжение» и подтвердите «Да» на экране телевизора LG"}

    try:
        async def _exec(client):
            if action == "power_off":
                await client.power_off()
                return {"message": "Команда выключения отправлена на LG TV"}
            if action == "vol_up":
                await client.volume_up()
                return {"message": "Громкость +"}
            if action == "vol_down":
                await client.volume_down()
                return {"message": "Громкость -"}
            if action == "ch_up":
                await client.channel_up()
                return {"message": "Канал +"}
            if action == "ch_down":
                await client.channel_down()
                return {"message": "Канал -"}
            if action == "mute":
                muted = bool(payload.get("mute", True))
                await client.set_mute(muted)
                return {"message": "Звук выключен" if muted else "Звук включён"}
            if action == "toast":
                text = (payload.get("message") or "").strip()[:140]
                if not text:
                    raise ValueError("Введите текст уведомления")
                await client.send_message(text)
                return {"message": "Уведомление отправлено на экран LG TV"}
            if action == "inputs":
                inputs = await client.get_inputs()
                items = [
                    {
                        "id": inp.get("id", ""),
                        "label": inp.get("label", inp.get("id", "")),
                        "connected": bool(inp.get("connected", False)),
                    }
                    for inp in (inputs or [])
                ]
                return {"inputs": items}
            if action == "set_input":
                inp_id = (payload.get("input_id") or "").strip()
                if not inp_id:
                    raise ValueError("Не указан HDMI-вход")
                await client.set_input(inp_id)
                return {"message": f"Переключено на вход {inp_id}"}
            if action == "apps":
                apps = await client.get_apps()
                items = [
                    {"id": a.get("id", ""), "title": a.get("title", a.get("id", ""))}
                    for a in (apps or [])
                ]
                items.sort(key=lambda x: x["title"].lower())
                return {"apps": items}
            if action == "launch_app":
                app_id = (payload.get("app_id") or "").strip()
                if not app_id:
                    raise ValueError("Не указано приложение")
                await client.launch_app(app_id)
                return {"message": f"Запуск приложения {app_id}"}
            raise ValueError("Неизвестная команда")

        res = _run_lg_coro(_exec, timeout=10)
        return True, res
    except ValueError as e:
        return False, {"error": str(e)}
    except Exception as e:
        logger.warning("LG TV command '%s' failed: %s", action, e)
        return False, {"error": "Ошибка управления LG TV. Подробности записаны в server.log."}


# ---------------- SAMSUNG TV (UE40H6410) ----------------

SAMSUNG_ALLOWED_KEYS = {
    "KEY_POWER", "KEY_POWEROFF", "KEY_VOLUP", "KEY_VOLDOWN", "KEY_MUTE",
    "KEY_CHUP", "KEY_CHDOWN", "KEY_UP", "KEY_DOWN", "KEY_LEFT", "KEY_RIGHT",
    "KEY_ENTER", "KEY_RETURN", "KEY_HOME", "KEY_MENU", "KEY_SOURCE",
}


def samsung_status():
    cfg = _load_tv_config()
    scfg = _samsung_cfg()
    ip = _resolve_samsung_ip()
    p8000 = bool(ip) and _tcp_open(ip, 8000, 0.25)
    p8001 = bool(ip) and _tcp_open(ip, 8001, 0.25)
    p8002 = bool(ip) and _tcp_open(ip, 8002, 0.25)
    p8080 = bool(ip) and _tcp_open(ip, 8080, 0.25)
    online = p8000 or p8001 or p8002 or p8080
    return {
        "ip": ip,
        "model": scfg.get("model", "UE40H6410 (H-series)"),
        "online": online,
        "has_h_series_config": bool(cfg.get("samsung_token") and cfg.get("samsung_session_id")),
        "ports": {"8000": p8000, "8001": p8001, "8002": p8002, "8080": p8080},
        "message": (
            "Телевизор Samsung в сети"
            if online
            else "Телевизор Samsung (UE40H6410) сейчас выключен"
        ),
    }


def samsung_update_config(token: str, session_id: str):
    token = (token or "").strip()
    session_id = (session_id or "").strip()
    if len(token) > 256 or len(session_id) > 128:
        return False, "Слишком длинное значение token или session_id"
    with _tv_lock:
        return _samsung_update_config_locked(token, session_id)


def _samsung_update_config_locked(token: str, session_id: str):
    cfg = _load_tv_config()
    if token:
        cfg["samsung_token"] = token
    elif "samsung_token" in cfg and not session_id:
        cfg.pop("samsung_token", None)
    if session_id:
        cfg["samsung_session_id"] = session_id
    elif "samsung_session_id" in cfg and not token:
        cfg.pop("samsung_session_id", None)
    _save_tv_config(cfg)
    return True, "Настройки Samsung H-series сохранены"


def samsung_send_key(key: str):
    if key not in SAMSUNG_ALLOWED_KEYS:
        return False, {"error": "Недопустимая кнопка пульта"}
    st = samsung_status()
    if not st["online"]:
        return False, {"error": f"Телевизор Samsung сейчас выключен ({st['ip']} недоступен)"}

    cfg = _load_tv_config()
    token_file = os.path.join(BASE_DIR, "samsung_token.txt")
    last_err = None

    try:
        from samsungtvws import SamsungTVWS
        port = 8002 if st["ports"]["8002"] else 8001
        tv = SamsungTVWS(host=st["ip"], port=port, token_file=token_file, timeout=5, name="HomeAdmin")
        tv.send_key(key)
        return True, {"message": f"Кнопка {key} отправлена на Samsung TV"}
    except Exception as e:
        last_err = str(e)

    if cfg.get("samsung_token") and cfg.get("samsung_session_id"):
        try:
            from samsungtvws.encrypted.remote import SamsungTVEncryptedCommand, SamsungTVEncryptedWS
            with SamsungTVEncryptedWS(
                host=st["ip"],
                token=cfg["samsung_token"],
                session_id=cfg["samsung_session_id"],
                port=8000,
                timeout=5,
                name="HomeAdmin",
            ) as remote:
                remote.send_command(SamsungTVEncryptedCommand.click(key))
            return True, {"message": f"Кнопка {key} отправлена (H-series encrypted)"}
        except Exception as e2:
            last_err = str(e2)

    logger.warning("Samsung TV rejected key %s: %s", key, last_err)
    return False, {
        "error": "Samsung TV не принял команду (проверьте запрос подтверждения на экране ТВ или PIN-сопряжение H-series). Подробности записаны в server.log."
    }
