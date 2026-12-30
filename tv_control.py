import asyncio
import json
import os
import logging
import queue
import socket
import threading
import time
import uuid

import paths
from common import load_devices_config, write_json_atomic

TV_CONFIG_FILE = str(paths.TV_CONFIG_FILE)
_tv_lock = threading.RLock()
logger = logging.getLogger("home_admin.tv")

TV_STATES = {
    "off",
    "connecting",
    "ready",
    "awaiting_confirmation",
    "no_response",
    "pairing_required",
}


_TV_QUEUE_STOP = object()


class _TVCommandTask:
    """Tracked TV command with deadline and explicit execution state."""

    def __init__(self, fn, deadline: float):
        self.command_id = uuid.uuid4().hex[:10]
        self.fn = fn
        self.created_at = time.monotonic()
        self.deadline = deadline
        self.state = "pending"  # pending | running | completed | failed | expired_before_start | result_unknown
        self.done_event = threading.Event()
        self.result = None
        self.error: Exception | None = None
        self.lock = threading.Lock()


class _TVCommandQueue:
    """Bounded per-TV sequential command queue with deadline enforcement & controlled shutdown."""

    def __init__(self, name: str, max_pending: int = 5, default_timeout: float = 12.0):
        self.name = name
        self.max_pending = max_pending
        self.default_timeout = default_timeout
        self._queue: queue.Queue = queue.Queue(maxsize=max_pending)
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._state = "off"

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            t = threading.Thread(target=self._run, name=f"TVQueue-{self.name}", daemon=True)
            t.start()
            self._worker = t

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _TV_QUEUE_STOP:
                self._queue.task_done()
                return
            task: _TVCommandTask = item
            with task.lock:
                if task.state != "pending" or time.monotonic() > task.deadline:
                    task.state = "expired_before_start"
                    task.done_event.set()
                    self._queue.task_done()
                    continue
                task.state = "running"
            try:
                val = task.fn()
                with task.lock:
                    task.result = val
                    if task.state == "running":
                        task.state = "completed"
            except Exception as e:
                with task.lock:
                    task.error = e
                    if task.state == "running":
                        task.state = "failed"
            finally:
                task.done_event.set()
                self._queue.task_done()

    def submit(self, fn, timeout: float | None = None):
        self._ensure_worker()
        wait_sec = float(timeout if timeout is not None else self.default_timeout)
        task = _TVCommandTask(fn, deadline=time.monotonic() + wait_sec)
        try:
            self._queue.put_nowait(task)
        except queue.Full:
            return False, {"error": "Очередь команд ТВ переполнена (максимум 5), подождите", "state": "rejected"}

        if not task.done_event.wait(timeout=wait_sec):
            with task.lock:
                if task.state == "pending":
                    task.state = "expired_before_start"
                    st = "expired_before_start"
                    msg = "Телевизор не ответил вовремя (команда истекла в очереди до выполнения)"
                elif task.state == "running":
                    task.state = "result_unknown"
                    st = "result_unknown"
                    msg = "Таймаут ожидания ответа ТВ (команда уже отправлена, результат неизвестен)"
                else:
                    st = task.state
                    msg = "Телевизор не ответил вовремя (таймаут команды)"
            self.set_state("no_response")
            return False, {"error": msg, "state": st, "command_id": task.command_id}

        with task.lock:
            st = task.state
            err = task.error
            val = task.result

        if st == "expired_before_start":
            self.set_state("no_response")
            return False, {"error": "Команда ТВ истекла до начала выполнения", "state": st, "command_id": task.command_id}
        if err is not None:
            logger.warning("TV queue [%s] command failed: %s", self.name, type(err).__name__)
            return False, {"error": "Ошибка выполнения команды ТВ. Подробности записаны в server.log.", "state": "failed", "command_id": task.command_id}
        return val

    def shutdown(self, timeout: float = 5.0) -> bool:
        with self._lock:
            t = self._worker
            self._worker = None
        if t is None or not t.is_alive():
            return True
        try:
            self._queue.put(_TV_QUEUE_STOP, timeout=1.0)
        except queue.Full:
            pass
        t.join(timeout=timeout)
        return not t.is_alive()

    def pending_count(self) -> int:
        return self._queue.qsize()

    def set_state(self, state: str) -> None:
        if state in TV_STATES:
            with self._lock:
                self._state = state

    def get_state(self) -> str:
        with self._lock:
            return self._state


_lg_queue = _TVCommandQueue("lg", max_pending=5, default_timeout=12.0)
_samsung_queue = _TVCommandQueue("samsung", max_pending=5, default_timeout=10.0)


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
        for p in (8001, 8002, 8000, 8080):
            if _tcp_open(ip, p, 0.4):
                return ip
    return ips[0] if ips else ""


def _load_tv_config():
    with _tv_lock:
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
    if not online:
        state = "off"
    elif not paired:
        state = "pairing_required"
    else:
        last_st = _lg_queue.get_state()
        state = last_st if last_st in ("connecting", "no_response", "awaiting_confirmation") else "ready"
    _lg_queue.set_state(state)
    return {
        "ip": ip,
        "mac": mac,
        "online": online,
        "paired": paired,
        "state": state,
        "queue_pending": _lg_queue.pending_count(),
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
    _lg_queue.set_state("awaiting_confirmation")
    try:
        async def _noop(client):
            return bool(client.client_key)

        ok = _run_lg_coro(_noop, timeout=45)
        if ok:
            _lg_queue.set_state("ready")
            return True, "Сопряжение с LG webOS выполнено, ключ сохранён"
        _lg_queue.set_state("pairing_required")
        return False, "Подтвердите запрос сопряжения на экране телевизора LG"
    except Exception as e:
        _lg_queue.set_state("no_response")
        logger.warning("LG TV pair failed: %s", e)
        return False, "Не удалось выполнить сопряжение с LG TV. Подробности записаны в server.log."


def _lg_command_direct(action: str, payload: dict):
    st = lg_status()
    if not st["online"]:
        return False, {"error": "Телевизор LG сейчас выключен — включите его или нажмите WoL", "state": "off"}
    if not st["paired"]:
        return False, {"error": "Сначала нажмите «🔗 Сопряжение» и подтвердите «Да» на экране телевизора LG", "state": "pairing_required"}

    _lg_queue.set_state("connecting")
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
        _lg_queue.set_state("ready")
        return True, res
    except ValueError as e:
        _lg_queue.set_state("ready")
        return False, {"error": str(e)}
    except Exception as e:
        _lg_queue.set_state("no_response")
        logger.warning("LG TV command '%s' failed: %s", action, e)
        return False, {"error": "Ошибка управления LG TV. Подробности записаны в server.log.", "state": "no_response"}


def lg_command(action: str, payload: dict = None):
    payload = payload or {}
    if action == "wol":
        mac = _lg_cfg().get("mac", "")
        send_wol(mac)
        return True, {"message": f"Wake-on-LAN отправлен на LG TV ({mac})"}
    return _lg_queue.submit(lambda: _lg_command_direct(action, payload))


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
    if not online:
        state = "off"
    else:
        last_st = _samsung_queue.get_state()
        state = last_st if last_st in ("connecting", "awaiting_confirmation", "no_response") else "ready"
    _samsung_queue.set_state(state)
    return {
        "ip": ip,
        "model": scfg.get("model", "UE40H6410 (H-series)"),
        "online": online,
        "state": state,
        "queue_pending": _samsung_queue.pending_count(),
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


def _samsung_send_key_direct(key: str):
    st = samsung_status()
    if not st["online"]:
        return False, {"error": f"Телевизор Samsung сейчас выключен ({st['ip']} недоступен)", "state": "off"}

    _samsung_queue.set_state("connecting")
    cfg = _load_tv_config()
    token_file = str(paths.DATA_DIR / "samsung_token.txt")
    last_err = None

    try:
        from samsungtvws import SamsungTVWS
        port = 8002 if st["ports"]["8002"] else 8001
        tv = SamsungTVWS(host=st["ip"], port=port, token_file=token_file, timeout=5, name="HomeAdmin")
        tv.send_key(key)
        _samsung_queue.set_state("ready")
        return True, {"message": f"Кнопка {key} отправлена на Samsung TV", "state": "ready"}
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
            _samsung_queue.set_state("ready")
            return True, {"message": f"Кнопка {key} отправлена (H-series encrypted)", "state": "ready"}
        except Exception as e2:
            last_err = str(e2)

    _samsung_queue.set_state("awaiting_confirmation")
    logger.warning("Samsung TV rejected key %s: %s", key, last_err)
    return False, {
        "error": "Samsung TV не принял команду (проверьте запрос подтверждения на экране ТВ или PIN-сопряжение H-series). Подробности записаны в server.log.",
        "state": "awaiting_confirmation",
    }


def samsung_send_key(key: str):
    if key not in SAMSUNG_ALLOWED_KEYS:
        return False, {"error": "Недопустимая кнопка пульта"}
    return _samsung_queue.submit(lambda: _samsung_send_key_direct(key))
