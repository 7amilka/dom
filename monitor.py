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

import paths
from common import write_json_atomic
from services.notifications import NotificationOutbox, ensure_outbox_schema

HISTORY_DB = str(paths.HISTORY_DB)
NOTIF_FILE = str(paths.NOTIF_FILE)

logger = logging.getLogger("home_admin.monitor")

_db_lock = threading.Lock()
_notif_lock = threading.Lock()
_mac_lock = threading.Lock()
_health_lock = threading.Lock()
_lifecycle_lock = threading.Lock()

_mac_lookup = None
_monitor_started = False
_monitor_state = "stopped"  # stopped | starting | running | failed
_monitor_thread = None
_stop_event = threading.Event()
_initialized_db_path = None

# Monitor health state
_last_monitor_ok_ts = 0.0
_last_monitor_error = ""
_last_sleep_gap = None
_wan_is_down = False
_wan_down_since = None
_last_podkop_state = None
_subsystem_health = {
    "devices": {"ok": None, "error": "", "last_ok_ts": None},
    "sqlite_sync": {"ok": None, "error": "", "last_ok_ts": None},
    "wan": {"ok": None, "error": "", "last_ok_ts": None},
    "podkop": {"ok": None, "error": "", "last_ok_ts": None},
    "notifications": {"ok": None, "error": "", "last_ok_ts": None},
}

# Alert cooldown timestamps & wake-from-sleep threshold
_last_alert_ts = {}
ALERT_COOLDOWN_SEC = 900  # 15 minutes
PRIVATE_MAC_PRUNE_DAYS = 30
SLEEP_GAP_THRESHOLD_SEC = 180.0

_LEGACY_DT_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}:\d{2})(?::(\d{2}))?$")


def _now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _hour_key(dt: datetime.datetime | None = None) -> str:
    d = dt or datetime.datetime.now()
    return d.strftime("%Y-%m-%d %H:00")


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


# ---------------- SQLITE PRESENCE HISTORY, EVENTS & QUALITY ----------------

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
                    icon TEXT DEFAULT '',
                    room TEXT DEFAULT '',
                    pos_x REAL,
                    pos_y REAL,
                    pinned INTEGER DEFAULT 0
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
            conn.execute("""
                CREATE TABLE IF NOT EXISTS system_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    device_mac TEXT DEFAULT '',
                    title TEXT NOT NULL,
                    details TEXT DEFAULT '',
                    duration_sec REAL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS network_quality_hourly (
                    hour_key TEXT PRIMARY KEY,
                    checks_ok INTEGER DEFAULT 0,
                    checks_fail INTEGER DEFAULT 0,
                    unobserved_gap_sec REAL DEFAULT 0,
                    outage_count INTEGER DEFAULT 0,
                    max_outage_sec REAL DEFAULT 0,
                    avg_ping_ms REAL,
                    ping_samples INTEGER DEFAULT 0
                )
            """)
            ensure_outbox_schema(conn)

            schema_version = conn.execute("PRAGMA user_version;").fetchone()[0]

            # Lightweight idempotent column migrations for devices_history
            cols = {r[1] for r in conn.execute("PRAGMA table_info(devices_history)").fetchall()}
            if "known" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN known INTEGER DEFAULT 0")
            if "note" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN note TEXT DEFAULT ''")
            if "icon" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN icon TEXT DEFAULT ''")
            if "room" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN room TEXT DEFAULT ''")
            if "pos_x" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN pos_x REAL")
            if "pos_y" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN pos_y REAL")
            if "pinned" not in cols:
                conn.execute("ALTER TABLE devices_history ADD COLUMN pinned INTEGER DEFAULT 0")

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
                schema_version = 2

            if schema_version < 3:
                ensure_outbox_schema(conn)
                conn.execute("PRAGMA user_version = 3")
                schema_version = 3

            if schema_version < 4:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sys_events_cat_ts ON system_events (category, id DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sys_events_mac ON system_events (device_mac, id DESC)")
                conn.execute("PRAGMA user_version = 4")
                schema_version = 4

            if schema_version < 5:
                from services.scenarios import ensure_scenarios_schema
                ensure_scenarios_schema(conn)
                conn.execute("PRAGMA user_version = 5")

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


def update_device_meta(
    mac: str,
    known=None,
    note=None,
    icon=None,
    room=None,
    pos_x=None,
    pos_y=None,
    pinned=None,
):
    init_db()
    mac = (mac or "").strip().lower()
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM devices_history WHERE mac=?", (mac,)).fetchone()
            px = float(pos_x) if pos_x is not None else None
            py = float(pos_y) if pos_y is not None else None
            if row is None:
                conn.execute(
                    """INSERT INTO devices_history
                       (mac, name, last_ip, vendor, is_private, first_seen, last_seen,
                        online_count, last_online, known, note, icon, room, pos_x, pos_y, pinned)
                       VALUES (?, '', '', '', ?, '', '', 0, 0, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        mac,
                        1 if is_private_mac(mac) else 0,
                        1 if known else 0,
                        (note or "")[:120],
                        (icon or "")[:8],
                        (room or "").strip()[:48],
                        px,
                        py,
                        1 if pinned else 0,
                    ),
                )
            else:
                new_known = row["known"] if known is None else (1 if known else 0)
                new_note = row["note"] if note is None else str(note).strip()[:120]
                new_icon = row["icon"] if icon is None else str(icon).strip()[:8]
                new_room = (row["room"] or "") if room is None else str(room).strip()[:48]
                new_px = row["pos_x"] if pos_x is None else px
                new_py = row["pos_y"] if pos_y is None else py
                new_pinned = (row["pinned"] or 0) if pinned is None else (1 if pinned else 0)
                conn.execute(
                    """UPDATE devices_history
                       SET known=?, note=?, icon=?, room=?, pos_x=?, pos_y=?, pinned=?
                       WHERE mac=?""",
                    (new_known, new_note, new_icon, new_room, new_px, new_py, new_pinned, mac),
                )
            conn.commit()
            updated = dict(
                conn.execute(
                    "SELECT mac, known, note, icon, COALESCE(room, '') AS room, pos_x, pos_y, COALESCE(pinned, 0) AS pinned "
                    "FROM devices_history WHERE mac=?",
                    (mac,),
                ).fetchone()
            )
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
                room = (row.get("room") or "") if row else ""
                pos_x = row.get("pos_x") if row else None
                pos_y = row.get("pos_y") if row else None
                pinned = bool(row.get("pinned")) if row else False

                effective_unknown = bool(d.get("unknown")) and not is_known
                d["known"] = is_known
                d["note"] = note
                d["icon"] = icon
                d["room"] = room
                d["pos_x"] = pos_x
                d["pos_y"] = pos_y
                d["pinned"] = pinned
                d["unknown"] = effective_unknown

                if row is None:
                    first_seen = now_str if online_int else ""
                    last_seen = now_str if online_int else ""
                    cnt = 1 if online_int else 0
                    conn.execute(
                        """INSERT INTO devices_history
                           (mac, name, last_ip, vendor, is_private, first_seen, last_seen,
                            online_count, last_online, known, note, icon, room, pos_x, pos_y, pinned)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', '', NULL, NULL, 0)""",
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
                              COALESCE(note, '') AS note, COALESCE(icon, '') AS icon,
                              COALESCE(room, '') AS room, pos_x, pos_y, COALESCE(pinned, 0) AS pinned
                       FROM devices_history
                       ORDER BY last_online DESC, last_seen DESC"""
                ).fetchall()
            ]
            return {"events": events, "devices": devices}
        finally:
            conn.close()


# ---------------- SYSTEM EVENTS & HOURLY QUALITY ----------------

def record_system_event(
    category: str,
    title: str,
    details: str = "",
    severity: str = "info",
    device_mac: str = "",
    duration_sec: float | None = None,
) -> int:
    init_db()
    now_str = _now_iso()
    with _db_lock:
        conn = _connect_db()
        try:
            cur = conn.execute(
                """INSERT INTO system_events (ts, category, severity, device_mac, title, details, duration_sec)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    now_str,
                    str(category)[:40],
                    str(severity)[:16],
                    str(device_mac or "").strip().lower()[:32],
                    str(title)[:160],
                    str(details or "")[:500],
                    float(duration_sec) if duration_sec is not None else None,
                ),
            )
            conn.execute("DELETE FROM system_events WHERE id NOT IN (SELECT id FROM system_events ORDER BY id DESC LIMIT 1000)")
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def get_system_events(category: str | None = None, mac: str | None = None, limit: int = 100) -> list[dict]:
    init_db()
    lim = max(1, min(500, int(limit or 100)))
    clauses = []
    params: list = []
    if category:
        clauses.append("category = ?")
        params.append(category.strip())
    if mac:
        clauses.append("device_mac = ?")
        params.append(mac.strip().lower())
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(lim)
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"SELECT id, ts, category, severity, device_mac, title, details, duration_sec "
                f"FROM system_events {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def record_network_quality(
    ok: bool | None = None,
    ping_ms: float | None = None,
    unobserved_gap_sec: float = 0.0,
    outage_duration_sec: float | None = None,
    hour_key: str | None = None,
) -> None:
    init_db()
    hk = hour_key or _hour_key()
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM network_quality_hourly WHERE hour_key = ?", (hk,)).fetchone()
            if row is None:
                checks_ok = 1 if ok is True else 0
                checks_fail = 1 if ok is False else 0
                gap = max(0.0, float(unobserved_gap_sec or 0.0))
                outage_cnt = 1 if outage_duration_sec is not None else 0
                max_out = float(outage_duration_sec) if outage_duration_sec is not None else 0.0
                avg_p = float(ping_ms) if ping_ms is not None else None
                p_samples = 1 if ping_ms is not None else 0
                conn.execute(
                    """INSERT INTO network_quality_hourly
                       (hour_key, checks_ok, checks_fail, unobserved_gap_sec, outage_count, max_outage_sec, avg_ping_ms, ping_samples)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (hk, checks_ok, checks_fail, gap, outage_cnt, max_out, avg_p, p_samples),
                )
            else:
                checks_ok = row["checks_ok"] + (1 if ok is True else 0)
                checks_fail = row["checks_fail"] + (1 if ok is False else 0)
                gap = (row["unobserved_gap_sec"] or 0.0) + max(0.0, float(unobserved_gap_sec or 0.0))
                outage_cnt = row["outage_count"] + (1 if outage_duration_sec is not None else 0)
                max_out = max(row["max_outage_sec"] or 0.0, float(outage_duration_sec or 0.0))
                p_samples = row["ping_samples"] or 0
                avg_p = row["avg_ping_ms"]
                if ping_ms is not None:
                    prev_sum = (avg_p or 0.0) * p_samples
                    p_samples += 1
                    avg_p = round((prev_sum + float(ping_ms)) / p_samples, 2)
                conn.execute(
                    """UPDATE network_quality_hourly
                       SET checks_ok=?, checks_fail=?, unobserved_gap_sec=?, outage_count=?, max_outage_sec=?, avg_ping_ms=?, ping_samples=?
                       WHERE hour_key=?""",
                    (checks_ok, checks_fail, gap, outage_cnt, max_out, avg_p, p_samples, hk),
                )
            # Keep last 30 days of hourly buckets
            cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:00")
            conn.execute("DELETE FROM network_quality_hourly WHERE hour_key < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()


def _aggregate_quality_window(conn: sqlite3.Connection, hours: int) -> dict:
    cutoff = (datetime.datetime.now() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:00")
    rows = conn.execute(
        "SELECT checks_ok, checks_fail, unobserved_gap_sec, outage_count, max_outage_sec, avg_ping_ms, ping_samples "
        "FROM network_quality_hourly WHERE hour_key >= ?",
        (cutoff,),
    ).fetchall()
    ok_sum = sum(r["checks_ok"] or 0 for r in rows)
    fail_sum = sum(r["checks_fail"] or 0 for r in rows)
    total = ok_sum + fail_sum
    avail = round((ok_sum / total) * 100.0, 2) if total > 0 else None
    gap_sec = sum(r["unobserved_gap_sec"] or 0.0 for r in rows)
    outages = sum(r["outage_count"] or 0 for r in rows)
    longest = max((r["max_outage_sec"] or 0.0 for r in rows), default=0.0)
    p_total = sum(r["ping_samples"] or 0 for r in rows)
    p_weighted = sum((r["avg_ping_ms"] or 0.0) * (r["ping_samples"] or 0) for r in rows if r["avg_ping_ms"] is not None)
    avg_ping = round(p_weighted / p_total, 2) if p_total > 0 else None
    return {
        "availability_pct": avail,
        "checks_ok": ok_sum,
        "checks_fail": fail_sum,
        "outage_count": outages,
        "longest_outage_sec": round(longest, 1),
        "unobserved_gap_min": round(gap_sec / 60.0, 1),
        "avg_ping_ms": avg_ping,
    }


def get_network_quality_report() -> dict:
    init_db()
    with _db_lock:
        conn = _connect_db()
        conn.row_factory = sqlite3.Row
        try:
            return {
                "last_24h": _aggregate_quality_window(conn, 24),
                "last_7d": _aggregate_quality_window(conn, 24 * 7),
            }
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


outbox = NotificationOutbox(
    db_path_getter=lambda: HISTORY_DB,
    send_fn=lambda text, category="info": send_telegram(text, category=category),
)


def enqueue_notification(text: str, category: str = "info", dedup_key: str = ""):
    init_db()
    return outbox.enqueue(text=text, category=category, dedup_key=dedup_key)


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


def _set_subsystem(name: str, ok: bool, err: str = "") -> None:
    with _health_lock:
        entry = _subsystem_health.setdefault(name, {"ok": None, "error": "", "last_ok_ts": None})
        entry["ok"] = ok
        entry["error"] = err
        if ok:
            entry["last_ok_ts"] = int(time.time())


def get_monitor_health() -> dict:
    with _health_lock:
        ok_ts = _last_monitor_ok_ts
        err = _last_monitor_error
        subsystems = {k: dict(v) for k, v in _subsystem_health.items()}
        sleep_gap = dict(_last_sleep_gap) if _last_sleep_gap else None
    with _lifecycle_lock:
        state = _monitor_state
        alive = bool(_monitor_thread and _monitor_thread.is_alive())
    age_sec = int(time.time() - ok_ts) if ok_ts else None
    monitor_ok = alive and (ok_ts > 0) and (age_sec is not None and age_sec < 180) and not err
    try:
        outbox_stats = outbox.get_stats() if os.path.exists(HISTORY_DB) else None
    except Exception:
        outbox_stats = None
    return {
        "state": state,
        "monitor_alive": alive,
        "monitor_ok": monitor_ok,
        "last_monitor_ok_ts": int(ok_ts) if ok_ts else None,
        "age_sec": age_sec,
        "last_monitor_error": err,
        "subsystems": subsystems,
        "last_sleep_gap": sleep_gap,
        "outbox": outbox_stats,
    }


def run_monitor_cycle(fetch_devices_fn, check_podkop_fn, suppress_notifications: bool = False):
    global _last_monitor_ok_ts, _last_monitor_error, _wan_is_down, _wan_down_since, _last_podkop_state
    errors = []
    devices = None
    newly_unknown = []

    # 1. Fetch devices
    try:
        devices = fetch_devices_fn()
        _set_subsystem("devices", True)
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:120]}"
        _set_subsystem("devices", False, msg)
        errors.append(f"devices: {msg}")
        logger.warning("Monitor devices fetch failed: %s", msg)

    # 2. SQLite sync & pruning
    if devices is not None:
        try:
            newly_unknown = sync_devices_history(devices)
            prune_stale_private_macs()
            for d in newly_unknown:
                record_system_event(
                    category="device",
                    severity="warning",
                    device_mac=d.get("mac", ""),
                    title=f"Новое устройство: {d.get('name') or d.get('mac')}",
                    details=f"IP: {d.get('ip') or '—'}, вендор: {d.get('vendor') or '—'}",
                )
            _set_subsystem("sqlite_sync", True)
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:120]}"
            _set_subsystem("sqlite_sync", False, msg)
            errors.append(f"sqlite_sync: {msg}")
            logger.exception("Monitor sqlite_sync failed")

    cfg = _load_notif()
    notif_ready = bool(cfg.get("enabled") and cfg.get("bot_token") and cfg.get("chat_id"))

    # 3. Notifications for unknown devices (enqueued into SQLite outbox)
    if notif_ready and not suppress_notifications:
        try:
            if cfg.get("alert_unknown_device"):
                for d in newly_unknown:
                    if not d.get("known") and _can_alert("unk:" + d["mac"]):
                        enqueue_notification(
                            format_unknown_device_alert(d),
                            category="unknown_device",
                            dedup_key="unk:" + d["mac"],
                        )
            _set_subsystem("notifications", True)
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:120]}"
            _set_subsystem("notifications", False, msg)
            errors.append(f"notifications: {msg}")

    # 4. WAN connectivity check & hourly quality recording
    try:
        wan_ok = _ping_ok("1.1.1.1") or _ping_ok("8.8.8.8")
        if not wan_ok:
            if not _wan_is_down:
                _wan_is_down = True
                _wan_down_since = time.time()
                record_system_event("wan", "Пропал интернет (WAN)", "1.1.1.1 и 8.8.8.8 не отвечают", severity="error")
            record_network_quality(ok=False)
            if cfg.get("alert_wan_down") and notif_ready and not suppress_notifications and _can_alert("wan_down"):
                enqueue_notification(
                    "🔴 <b>Пропал интернет (WAN)</b>\n1.1.1.1 и 8.8.8.8 не отвечают.",
                    category="wan_down",
                    dedup_key="wan_down",
                )
        else:
            outage_dur = None
            if _wan_is_down:
                outage_dur = max(0.0, time.time() - (_wan_down_since or time.time()))
                _wan_is_down = False
                _wan_down_since = None
                record_system_event(
                    "wan",
                    "Интернет (WAN) восстановлен",
                    f"Длительность сбоя: {int(outage_dur)} с",
                    severity="info",
                    duration_sec=outage_dur,
                )
                if cfg.get("alert_wan_down") and notif_ready and not suppress_notifications:
                    enqueue_notification(
                        "🟢 <b>Интернет восстановлен</b>",
                        category="wan_up",
                        dedup_key="wan_up",
                    )
            record_network_quality(ok=True, outage_duration_sec=outage_dur)
        _set_subsystem("wan", True)
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:120]}"
        _set_subsystem("wan", False, msg)
        errors.append(f"wan: {msg}")

    # 5. Podkop check
    try:
        podkop_state = check_podkop_fn()
        if podkop_state in ("running", "stopped") and _last_podkop_state != podkop_state:
            if _last_podkop_state is not None:
                sev = "warning" if podkop_state == "stopped" else "info"
                title = "Podkop (sing-box) остановился" if podkop_state == "stopped" else "Podkop (sing-box) запущен"
                record_system_event("podkop", title, f"Состояние изменилось: {_last_podkop_state} -> {podkop_state}", severity=sev)
            _last_podkop_state = podkop_state
        if cfg.get("alert_podkop_down") and (podkop_state == "stopped" or podkop_state is False):
            if notif_ready and not suppress_notifications and _can_alert("podkop_down"):
                enqueue_notification(
                    "🛡️ <b>Podkop (sing-box) остановился</b> на роутере AX3000T.",
                    category="podkop_down",
                    dedup_key="podkop_down",
                )
        _set_subsystem("podkop", True)
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:120]}"
        _set_subsystem("podkop", False, msg)
        errors.append(f"podkop: {msg}")

    with _health_lock:
        if not errors:
            _last_monitor_ok_ts = time.time()
            _last_monitor_error = ""
        else:
            _last_monitor_error = "; ".join(errors)[:240]


def stop_monitor(timeout: float = 5.0):
    global _monitor_started, _monitor_thread, _monitor_state
    with _lifecycle_lock:
        _stop_event.set()
        t = _monitor_thread
        _monitor_thread = None
        _monitor_started = False
        _monitor_state = "stopped"
    if t and t.is_alive():
        t.join(timeout=timeout)
    outbox.stop(timeout=timeout)


def start_monitor(fetch_devices_fn, check_podkop_fn, interval: float = 60.0, initial_delay: float = 2.0):
    global _monitor_started, _monitor_thread, _monitor_state, _last_monitor_error, _last_sleep_gap
    with _lifecycle_lock:
        if _monitor_state == "running" and _monitor_thread is not None and _monitor_thread.is_alive():
            return
        _monitor_state = "starting"
        _stop_event.clear()

    try:
        init_db()
    except Exception as e:
        with _lifecycle_lock:
            _monitor_state = "failed"
            _monitor_started = False
        with _health_lock:
            _last_monitor_error = f"init_db: {type(e).__name__}: {str(e)[:120]}"
        raise

    outbox.start()

    def _loop():
        global _last_sleep_gap
        if initial_delay > 0 and _stop_event.wait(initial_delay):
            return
        last_mono = time.monotonic()
        last_wall = time.time()
        first_iter = True
        while not _stop_event.is_set():
            cycle_start_mono = time.monotonic()
            cycle_start_wall = time.time()
            suppress = False
            if not first_iter:
                mono_gap = cycle_start_mono - last_mono
                wall_gap = cycle_start_wall - last_wall
                gap = max(mono_gap, wall_gap)
                if gap > SLEEP_GAP_THRESHOLD_SEC:
                    suppress = True
                    with _health_lock:
                        _last_sleep_gap = {
                            "detected_at": int(cycle_start_wall),
                            "gap_sec": round(gap, 1),
                        }
                    try:
                        record_network_quality(unobserved_gap_sec=gap)
                        record_system_event(
                            "system",
                            "Пробуждение после сна / паузы наблюдения",
                            f"Пауза наблюдения {int(gap)} с; массовые алерты подавлены",
                            severity="info",
                            duration_sec=gap,
                        )
                    except Exception:
                        pass
                    logger.info("Wake-from-sleep gap detected (%.1fs); suppressing alert flood for recovery cycle", gap)
            first_iter = False

            run_monitor_cycle(fetch_devices_fn, check_podkop_fn, suppress_notifications=suppress)
            last_mono = time.monotonic()
            last_wall = time.time()

            elapsed = last_mono - cycle_start_mono
            wait_sec = max(1.0, float(interval) - elapsed)
            if _stop_event.wait(wait_sec):
                break

    with _lifecycle_lock:
        t = threading.Thread(target=_loop, name="HomeAdminMonitor", daemon=True)
        t.start()
        _monitor_thread = t
        _monitor_started = True
        _monitor_state = "running"
