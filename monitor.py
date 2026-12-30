import datetime
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import requests

from common import BASE_DIR, write_json_atomic

HISTORY_DB = os.path.join(BASE_DIR, "history.db")
NOTIF_FILE = os.path.join(BASE_DIR, "notifications.json")

logger = logging.getLogger("home_admin.monitor")

_db_lock = threading.Lock()
_notif_lock = threading.Lock()
_mac_lock = threading.Lock()
_health_lock = threading.Lock()

_mac_lookup = None
_monitor_started = False
_monitor_thread = None
_initialized_db_path = None

# Monitor health state
_last_monitor_ok_ts = 0.0
_last_monitor_error = ""

# Alert cooldown timestamps
_last_alert_ts = {}
ALERT_COOLDOWN_SEC = 900  # 15 minutes
PRIVATE_MAC_PRUNE_DAYS = 30

_LEGACY_DT_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}:\d{2})(?::(\d{2}))?$")


def _now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _convert_legacy_ts(val: str) -> str:
    if not val:
        return val or ""
    m = _LEGACY_DT_RE.match(val.strip())
    if not m:
        return val
    dd, mm, yyyy, hhmm, ss = m.groups()
    return f"{yyyy}-{mm}-{dd} {hhmm}:{ss or '00'}"


def _get_mac_lookup():
    global _mac_lookup
    with _mac_lock:
        if _mac_lookup is None:
            try:
                from mac_vendor_lookup import MacLookup
                _mac_lookup = MacLookup()
            except Exception:
                _mac_lookup = False
        return _mac_lookup


def is_private_mac(mac: str) -> bool:
    try:
        first_octet = int(mac.split(":")[0], 16)
        return (first_octet & 2) != 0
    except Exception:
        return False


def lookup_vendor(mac: str):
    priv = is_private_mac(mac)
    if priv:
        return "Приватный MAC (iPhone/Mac)", True
    ml = _get_mac_lookup()
    if ml:
        try:
            v = ml.lookup(mac)
            if v:
                return v, False
        except Exception:
            pass
    return "Неизвестный производитель", False


# ---------------- SQLITE PRESENCE HISTORY ----------------

def _connect_db():
    conn = sqlite3.connect(HISTORY_DB, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(force: bool = False):
    global _initialized_db_path
    with _db_lock:
        if not force and _initialized_db_path == HISTORY_DB and os.path.exists(HISTORY_DB):
            return
        conn = _connect_db()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS devices_history (
                    mac TEXT PRIMARY KEY,
                    name TEXT,
                    last_ip TEXT,
                    vendor TEXT,
                    is_private INTEGER DEFAULT 0,
                    first_seen TEXT,
                    last_seen TEXT,
                    online_count INTEGER DEFAULT 0,
                    last_online INTEGER DEFAULT 0,
                    known INTEGER DEFAULT 0,
                    note TEXT DEFAULT '',
                    icon TEXT DEFAULT ''
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS revoked_sessions (
                    nonce TEXT PRIMARY KEY,
                    exp REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS presence_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    mac TEXT,
                    name TEXT,
                    ip TEXT,
                    event TEXT
                )
            """)

            schema_version = conn.execute("PRAGMA user_version;").fetchone()[0]

            # Lightweight schema migration for existing DBs
            cols = {r[1] for r in conn.execute("PRAGMA table_info(devices_history)").fetchall()}
            if "known" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN known INTEGER DEFAULT 0")
            if "note" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN note TEXT DEFAULT ''")
            if "icon" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN icon TEXT DEFAULT ''")

            # Migrate legacy DD.MM.YYYY HH:MM timestamps to ISO-8601 (only until schema version 2)
            if schema_version < 2:
                rows = conn.execute("SELECT mac, first_seen, last_seen FROM devices_history").fetchall()
                for mac, fs, ls in rows:
                    nfs = _convert_legacy_ts(fs or "")
                    nls = _convert_legacy_ts(ls or "")
                    if nfs != (fs or "") or nls != (ls or ""):
                        conn.execute(
                            "UPDATE devices_history SET first_seen=?, last_seen=? WHERE mac=?",
                            (nfs, nls, mac),
                        )

                ev_rows = conn.execute("SELECT id, ts FROM presence_events").fetchall()
                for eid, ts in ev_rows:
                    nts = _convert_legacy_ts(ts or "")
                    if nts != (ts or ""):
                        conn.execute("UPDATE presence_events SET ts=? WHERE id=?", (nts, eid))
                conn.execute("PRAGMA user_version = 2")

            conn.commit()
            _initialized_db_path = HISTORY_DB
        finally:
            conn.close()


def prune_stale_private_macs(days: int = PRIVATE_MAC_PRUNE_DAYS) -> int:
    init_db()
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        conn = _connect_db()
        try:
            cur = conn.execute(
                """DELETE FROM devices_history
                   WHERE is_private = 1 AND COALESCE(known, 0) = 0 AND last_online = 0
                     AND last_seen != '' AND last_seen < ?""",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def update_device_meta(mac: str, known=None, note=None, icon=None):
    init_db()
    mac = (mac or "").strip().lower()
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM devices_history WHERE mac=?", (mac,)).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO devices_history
                       (mac, name, last_ip, vendor, is_private, first_seen, last_seen, online_count, last_online, known, note, icon)
                       VALUES (?, '', '', '', ?, '', '', 0, 0, ?, ?, ?)""",
                    (
                        mac,
                        1 if is_private_mac(mac) else 0,
                        1 if known else 0,
                        (note or "")[:120],
                        (icon or "")[:8],
                    ),
                )
            else:
                new_known = row["known"] if known is None else (1 if known else 0)
                new_note = row["note"] if note is None else str(note).strip()[:120]
                new_icon = row["icon"] if icon is None else str(icon).strip()[:8]
                conn.execute(
                    "UPDATE devices_history SET known=?, note=?, icon=? WHERE mac=?",
                    (new_known, new_note, new_icon, mac),
                )
            conn.commit()
            updated = dict(conn.execute("SELECT mac, known, note, icon FROM devices_history WHERE mac=?", (mac,)).fetchone())
            return updated
        finally:
            conn.close()


def sync_devices_history(devices: list):
    """Update devices_history & log transitions; return list of newly seen/online unknown devices."""
    init_db()
    now_str = _now_iso()
    newly_unknown = []

    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            existing = {
                row["mac"]: dict(row)
                for row in conn.execute("SELECT * FROM devices_history").fetchall()
            }
            for d in devices:
                mac = d["mac"].lower()
                vendor, priv = lookup_vendor(mac)
                d["vendor"] = vendor
                d["is_private_mac"] = priv

                row = existing.get(mac)
                online_int = 1 if d.get("online") else 0
                is_known = bool(row["known"]) if row else False
                note = (row["note"] or "") if row else ""
                icon = (row["icon"] or "") if row else ""

                # If user marked device as known, it's no longer flagged as unknown alert
                effective_unknown = bool(d.get("unknown")) and not is_known
                d["known"] = is_known
                d["note"] = note
                d["icon"] = icon
                d["unknown"] = effective_unknown

                if row is None:
                    first_seen = now_str if online_int else ""
                    last_seen = now_str if online_int else ""
                    cnt = 1 if online_int else 0
                    conn.execute(
                        """INSERT INTO devices_history
                           (mac, name, last_ip, vendor, is_private, first_seen, last_seen, online_count, last_online, known, note, icon)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '')""",
                        (mac, d["name"], d.get("ip", ""), vendor, 1 if priv else 0, first_seen, last_seen, cnt, online_int),
                    )
                    if online_int:
                        ev = "new_device" if effective_unknown else "online"
                        conn.execute(
                            "INSERT INTO presence_events (ts, mac, name, ip, event) VALUES (?, ?, ?, ?, ?)",
                            (now_str, mac, d["name"], d.get("ip", ""), ev),
                        )
                        if effective_unknown:
                            newly_unknown.append(d)
                    d["first_seen"] = first_seen or "—"
                    d["last_seen"] = last_seen or "—"
                    d["online_count"] = cnt
                else:
                    first_seen = row["first_seen"] or (now_str if online_int else "")
                    last_seen = now_str if online_int else (row["last_seen"] or "")
                    prev_online = row["last_online"]
                    cnt = row["online_count"] + (1 if (online_int and not prev_online) else 0)
                    conn.execute(
                        """UPDATE devices_history
                           SET name=?, last_ip=?, vendor=?, is_private=?, first_seen=?, last_seen=?, online_count=?, last_online=?
                           WHERE mac=?""",
                        (d["name"], d.get("ip", ""), vendor, 1 if priv else 0, first_seen, last_seen, cnt, online_int, mac),
                    )
                    if online_int and not prev_online:
                        ev = "new_device" if effective_unknown else "online"
                        conn.execute(
                            "INSERT INTO presence_events (ts, mac, name, ip, event) VALUES (?, ?, ?, ?, ?)",
                            (now_str, mac, d["name"], d.get("ip", ""), ev),
                        )
                        if effective_unknown:
                            newly_unknown.append(d)
                    elif (not online_int) and prev_online:
                        conn.execute(
                            "INSERT INTO presence_events (ts, mac, name, ip, event) VALUES (?, ?, ?, ?, ?)",
                            (now_str, mac, d["name"], d.get("ip", ""), "offline"),
                        )
                    d["first_seen"] = first_seen or "—"
                    d["last_seen"] = last_seen or "—"
                    d["online_count"] = cnt

            conn.execute("DELETE FROM presence_events WHERE id NOT IN (SELECT id FROM presence_events ORDER BY id DESC LIMIT 500)")
            conn.commit()
        finally:
            conn.close()

    return newly_unknown


def get_presence_history(limit: int = 80):
    init_db()
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            events = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, ts, mac, name, ip, event FROM presence_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            devices = [
                dict(r)
                for r in conn.execute(
                    """SELECT mac, name, last_ip, vendor, is_private, first_seen, last_seen,
                              online_count, last_online, COALESCE(known, 0) AS known,
                              COALESCE(note, '') AS note, COALESCE(icon, '') AS icon
                       FROM devices_history
                       ORDER BY last_online DESC, last_seen DESC"""
                ).fetchall()
            ]
            return {"events": events, "devices": devices}
        finally:
            conn.close()


# ---------------- TELEGRAM NOTIFICATIONS ----------------

def _default_notif_config():
    return {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
        "alert_unknown_device": True,
        "alert_wan_down": True,
        "alert_podkop_down": True,
        "log": [],
    }


def _load_notif():
    with _notif_lock:
        if not os.path.exists(NOTIF_FILE):
            return _default_notif_config()
        try:
            with open(NOTIF_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            base = _default_notif_config()
            base.update(data)
            return base
        except Exception:
            return _default_notif_config()


def _save_notif(cfg: dict):
    with _notif_lock:
        write_json_atomic(NOTIF_FILE, cfg)


def _mask_token(tok: str) -> str:
    if not tok:
        return ""
    if len(tok) <= 10:
        return "***"
    return tok[:5] + "..." + tok[-4:]


def get_notif_config_masked():
    cfg = _load_notif()
    return {
        "enabled": bool(cfg.get("enabled")),
        "has_token": bool(cfg.get("bot_token")),
        "token_masked": _mask_token(cfg.get("bot_token", "")),
        "chat_id": cfg.get("chat_id", ""),
        "alert_unknown_device": bool(cfg.get("alert_unknown_device", True)),
        "alert_wan_down": bool(cfg.get("alert_wan_down", True)),
        "alert_podkop_down": bool(cfg.get("alert_podkop_down", True)),
    }


def update_notif_config(payload: dict):
    cfg = _load_notif()
    if "enabled" in payload:
        cfg["enabled"] = bool(payload["enabled"])
    if "chat_id" in payload:
        cfg["chat_id"] = str(payload["chat_id"]).strip()
    if payload.get("bot_token"):
        tok = str(payload["bot_token"]).strip()
        if "..." not in tok:
            cfg["bot_token"] = tok
    if "alert_unknown_device" in payload:
        cfg["alert_unknown_device"] = bool(payload["alert_unknown_device"])
    if "alert_wan_down" in payload:
        cfg["alert_wan_down"] = bool(payload["alert_wan_down"])
    if "alert_podkop_down" in payload:
        cfg["alert_podkop_down"] = bool(payload["alert_podkop_down"])
    _save_notif(cfg)
    return get_notif_config_masked()


def get_notif_log():
    cfg = _load_notif()
    return {"log": list(reversed(cfg.get("log", [])[-50:]))}


def format_unknown_device_alert(d: dict) -> str:
    name = html.escape(str(d.get("name") or "—"))
    ip = html.escape(str(d.get("ip") or "—"))
    mac = html.escape(str(d.get("mac") or "—"))
    vendor = html.escape(str(d.get("vendor") or "—"))
    return (
        f"⚠️ <b>Новое устройство в Wi-Fi</b>\n"
        f"Имя: {name}\n"
        f"IP: {ip}\n"
        f"MAC: <code>{mac}</code>\n"
        f"Вендор: {vendor}"
    )


def send_telegram(text: str, category: str = "info", force: bool = False):
    cfg = _load_notif()
    ts = _now_iso()
    token = cfg.get("bot_token", "").strip()
    chat_id = cfg.get("chat_id", "").strip()

    if not force and not cfg.get("enabled"):
        return False, "Уведомления Telegram отключены"
    if not token or not chat_id:
        return False, "Укажите Bot Token и Chat ID"

    ok = False
    status_msg = ""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    max_retries = 2  # up to 2 retries on network errors / HTTP 5xx, never on 4xx
    for attempt in range(max_retries + 1):
        retryable = False
        try:
            r = requests.post(url, json=payload, timeout=10)
            if r.status_code == 200 and r.json().get("ok"):
                ok = True
                status_msg = "Доставлено"
                break
            status_msg = f"Ошибка Telegram API ({r.status_code})"
            retryable = r.status_code >= 500
        except requests.RequestException as e:
            status_msg = f"Ошибка отправки: {type(e).__name__}"
            retryable = True
        except Exception as e:
            status_msg = f"Ошибка отправки: {type(e).__name__}"
            break
        if not retryable or attempt >= max_retries:
            break
        logger.warning("Telegram send failed (%s), retry %d/%d", status_msg, attempt + 1, max_retries)
        time.sleep(0.5 * (attempt + 1))

    cfg = _load_notif()
    log = cfg.get("log", [])
    log.append({"ts": ts, "category": category, "text": text[:240], "ok": ok, "status": status_msg})
    cfg["log"] = log[-50:]
    _save_notif(cfg)
    return ok, status_msg


# ---------------- 60s BACKGROUND MONITOR ----------------

def _can_alert(key: str) -> bool:
    now = time.time()
    prev = _last_alert_ts.get(key, 0)
    if now - prev >= ALERT_COOLDOWN_SEC:
        _last_alert_ts[key] = now
        return True
    return False


def _ping_ok(host: str) -> bool:
    try:
        res = subprocess.run(
            ["ping", "-n", "1", "-w", "1500", host],
            capture_output=True,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return res.returncode == 0
    except Exception:
        return False


def get_monitor_health() -> dict:
    with _health_lock:
        ok_ts = _last_monitor_ok_ts
        err = _last_monitor_error
    alive = bool(_monitor_thread and _monitor_thread.is_alive())
    age_sec = int(time.time() - ok_ts) if ok_ts else None
    monitor_ok = alive and (ok_ts > 0) and (age_sec is not None and age_sec < 180) and not err
    return {
        "monitor_alive": alive,
        "monitor_ok": monitor_ok,
        "last_monitor_ok_ts": int(ok_ts) if ok_ts else None,
        "age_sec": age_sec,
        "last_monitor_error": err,
    }


def run_monitor_cycle(fetch_devices_fn, check_podkop_fn):
    global _last_monitor_ok_ts, _last_monitor_error
    try:
        devices = fetch_devices_fn()
        newly_unknown = sync_devices_history(devices)
        prune_stale_private_macs()
        cfg = _load_notif()

        if cfg.get("enabled") and cfg.get("bot_token") and cfg.get("chat_id"):
            if cfg.get("alert_unknown_device"):
                for d in newly_unknown:
                    if not d.get("known") and _can_alert("unk:" + d["mac"]):
                        send_telegram(format_unknown_device_alert(d), category="unknown_device")

            if cfg.get("alert_wan_down"):
                if not _ping_ok("1.1.1.1") and not _ping_ok("8.8.8.8"):
                    if _can_alert("wan_down"):
                        send_telegram("🔴 <b>Пропал интернет (WAN)</b>\n1.1.1.1 и 8.8.8.8 не отвечают.", category="wan_down")

            if cfg.get("alert_podkop_down"):
                podkop_state = check_podkop_fn()
                if podkop_state == "stopped" or podkop_state is False:
                    if _can_alert("podkop_down"):
                        send_telegram("🛡️ <b>Podkop (sing-box) остановился</b> на роутере AX3000T.", category="podkop_down")

        with _health_lock:
            _last_monitor_ok_ts = time.time()
            _last_monitor_error = ""
    except Exception as e:
        logger.exception("Background monitor cycle failed")
        with _health_lock:
            _last_monitor_error = f"{type(e).__name__}: {str(e)[:120]}"


def start_monitor(fetch_devices_fn, check_podkop_fn):
    global _monitor_started, _monitor_thread
    if _monitor_started:
        return
    _monitor_started = True
    init_db()

    def _loop():
        time.sleep(2)
        while True:
            run_monitor_cycle(fetch_devices_fn, check_podkop_fn)
            time.sleep(60)

    _monitor_thread = threading.Thread(target=_loop, name="HomeAdminMonitor", daemon=True)
    _monitor_thread.start()
