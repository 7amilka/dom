from collections import deque
import concurrent.futures
import datetime
import hashlib
import json
import logging
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import requests
from flask import (
    Flask,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from urllib.parse import urlparse
from werkzeug.exceptions import HTTPException

BASE_DIR = r"C:\Users\aidar\home-admin"
BACKUPS_DIR = r"C:\Users\aidar\ax3000t\backups\auto"
BACKUP_SCRIPT = r"C:\Users\aidar\ax3000t\backup_router.py"
ADB_EXE = r"C:\lite-kit\tools\adb.exe"
SPEEDTEST_FILE = os.path.join(BASE_DIR, "speedtest_history.json")

sys.path.insert(0, BASE_DIR)
from common import acquire_single_instance_mutex, load_devices_config, setup_logging, write_json_atomic
import auth
from router_client import RouterUnavailableError, router
import tv_control
import monitor

logger = setup_logging()

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB

# Runtime state for deltas, caches, timers & locks
_state_lock = threading.Lock()
_prev_cpu = None
_prev_net = None
_stats_buffer = deque(maxlen=60)
_stats_thread_started = False

_devices_cache_lock = threading.Lock()
_devices_cache = {"ts": 0.0, "data": None}
DEVICES_CACHE_TTL = 2.0

_speedtest_lock = threading.Lock()
_adblock_pause_timer = None
_adblock_paused_until = 0

DOMAIN_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)+$")
HOST_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}$")
IPV4_RE = re.compile(r"^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$")
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}[:\-]){5}[0-9a-fA-F]{2}$")
UCI_SEC_RE = re.compile(r"^[a-zA-Z0-9_]{1,40}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
CTRL_AND_HTML_RE = re.compile(r"[\x00-\x1f\x7f<>\x22\x27\x60]+")

MUTATING_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s or "")


def _sanitize_hostname(name: str) -> str:
    cleaned = CTRL_AND_HTML_RE.sub("", str(name or "")).strip()
    return cleaned[:64]


def _is_https_request() -> bool:
    if request.is_secure:
        return True
    # Trust X-Forwarded-Proto only from a local reverse proxy (Caddy/mkcert on this laptop)
    if request.remote_addr in ("127.0.0.1", "::1"):
        return request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    return False


def _set_session_cookie(resp, token: str):
    resp.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=auth.SESSION_TTL,
        httponly=True,
        samesite="Lax",
        secure=_is_https_request(),
    )


def _normalize_host(netloc: str, scheme: str) -> str:
    host = (netloc or "").strip().lower()
    if scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    elif scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    return host


def _log_origin_reject(reason: str):
    # Never log passwords/cookies: only routing metadata.
    logger.warning(
        "Origin check rejected (%s): path=%s host=%s origin=%r referer=%r sec-fetch-site=%r",
        reason,
        request.path,
        request.host,
        request.headers.get("Origin"),
        request.headers.get("Referer"),
        request.headers.get("Sec-Fetch-Site"),
    )


def _check_origin_host() -> bool:
    origin = request.headers.get("Origin")
    referer = request.headers.get("Referer")
    req_scheme = "https" if _is_https_request() else (request.scheme or "http").lower()
    expected_host = _normalize_host(request.host, req_scheme)

    if origin is not None and origin.strip().lower() == "null":
        # Browsers send "Origin: null" on form POST when Referrer-Policy is no-referrer,
        # in sandboxed frames, etc. Sec-Fetch-Site is set by the browser and cannot be
        # forged by cross-site pages, so trust only an explicit same-origin value.
        if request.headers.get("Sec-Fetch-Site", "").strip().lower() == "same-origin":
            return True
        _log_origin_reject("origin null without same-origin Sec-Fetch-Site")
        return False

    candidate = origin if origin else referer
    if candidate:
        try:
            parsed = urlparse(candidate)
            scheme = (parsed.scheme or req_scheme).lower()
            if _normalize_host(parsed.netloc, scheme) != expected_host:
                _log_origin_reject("host mismatch")
                return False
        except Exception:
            _log_origin_reject("unparsable origin/referer")
            return False
    return True


def tcp_check(host: str, port: int, timeout: float = 1.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _decode_win(b: bytes) -> str:
    for enc in ("cp866", "utf-8", "cp1251"):
        try:
            return b.decode(enc)
        except Exception:
            pass
    return b.decode("utf-8", errors="replace")


def ping_once_ms(target: str, timeout_ms: int = 1200):
    try:
        res = subprocess.run(
            ["ping", "-n", "1", "-w", str(timeout_ms), target],
            capture_output=True,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        out = _decode_win(res.stdout or b"")
        if res.returncode != 0:
            return None
        m = re.search(r"(?:time|время)[=<]\s*(\d+(?:\.\d+)?)\s*(?:ms|мс)", out, re.IGNORECASE)
        if m:
            return float(m.group(1))
        if "TTL=" in out or "ttl=" in out:
            return 1.0
        return None
    except Exception:
        return None


# ---------------- SECURITY HEADERS & ERROR HANDLERS ----------------

@app.after_request
def add_security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    return resp


@app.errorhandler(RouterUnavailableError)
def handle_router_unavailable(e):
    return jsonify({"ok": False, "error": str(e)}), 503


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": e.description or e.name}), e.code
        return e
    logger.exception("Unhandled error on %s %s", request.method, request.path)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Внутренняя ошибка сервера"}), 500
    return jsonify({"ok": False, "error": "Внутренняя ошибка сервера"}), 500


# ---------------- AUTH & CSRF MIDDLEWARE ----------------

@app.before_request
def require_auth_and_csrf():
    path = request.path
    if path.startswith("/static/"):
        return None

    if path == "/login":
        if request.method in MUTATING_METHODS and not _check_origin_host():
            return jsonify({"ok": False, "error": "Недопустимый Origin"}), 403
        return None

    token = request.cookies.get(auth.SESSION_COOKIE)
    if not auth.verify_session_token(token):
        if path.startswith("/api/") or request.method in MUTATING_METHODS:
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return redirect(url_for("login_page"))

    if request.method in MUTATING_METHODS:
        if not _check_origin_host():
            return jsonify({"ok": False, "error": "CSRF: недопустимый Origin/Referer"}), 403
        if path.startswith("/api/") and not request.is_json:
            return jsonify({"ok": False, "error": "Требуется Content-Type: application/json"}), 415
        csrf_hdr = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
        if not auth.verify_csrf_token(token, csrf_hdr):
            return jsonify({"ok": False, "error": "Неверный или отсутствует CSRF-токен"}), 403

    return None


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if request.method == "GET":
        token = request.cookies.get(auth.SESSION_COOKIE)
        if auth.verify_session_token(token):
            return redirect(url_for("index"))
        return render_template("login.html", error=None, csrf_token=auth.create_login_csrf_token())

    client_ip = request.remote_addr or "unknown"
    allowed, retry_after = auth.login_limiter.check(client_ip)
    if not allowed:
        msg = f"Слишком много попыток входа. Повторите через {retry_after} сек."
        if request.is_json:
            resp = make_response(jsonify({"ok": False, "error": msg}), 429)
        else:
            resp = make_response(render_template("login.html", error=msg, csrf_token=auth.create_login_csrf_token()), 429)
        resp.headers["Retry-After"] = str(retry_after)
        return resp

    csrf_tok = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
    if not auth.verify_login_csrf_token(csrf_tok):
        msg = "Сессия формы входа устарела, обновите страницу"
        if request.is_json:
            return jsonify({"ok": False, "error": msg}), 403
        return render_template("login.html", error=msg, csrf_token=auth.create_login_csrf_token()), 403

    if request.is_json:
        pw = (request.get_json(silent=True) or {}).get("password", "")
    else:
        pw = request.form.get("password", "")

    if auth.verify_password(pw):
        auth.login_limiter.reset(client_ip)
        token = auth.create_session_token()
        if request.is_json:
            resp = make_response(jsonify({"ok": True, "csrf_token": auth.get_csrf_token_for_session(token)}))
        else:
            resp = make_response(redirect(url_for("index")))
        _set_session_cookie(resp, token)
        return resp

    auth.login_limiter.record_failure(client_ip)
    if request.is_json:
        return jsonify({"ok": False, "error": "Неверный пароль"}), 401
    return render_template("login.html", error="Неверный пароль", csrf_token=auth.create_login_csrf_token()), 401


@app.route("/logout", methods=["POST"])
def logout():
    token = request.cookies.get(auth.SESSION_COOKIE)
    auth.revoke_session_token(token)
    if request.is_json:
        resp = make_response(jsonify({"ok": True}))
    else:
        resp = make_response(redirect(url_for("login_page")))
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp


@app.route("/api/auth/logout-all", methods=["POST"])
def api_logout_all():
    auth.revoke_all_sessions()
    resp = make_response(jsonify({"ok": True, "message": "Все сессии завершены"}))
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp


@app.route("/api/auth/change-password", methods=["POST"])
def api_change_password():
    body = request.get_json(silent=True) or {}
    ok, msg = auth.change_password(body.get("current_password", ""), body.get("new_password", ""))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    new_token = auth.create_session_token()
    new_csrf = auth.get_csrf_token_for_session(new_token)
    resp = make_response(jsonify({"ok": True, "message": msg, "csrf_token": new_csrf}))
    _set_session_cookie(resp, new_token)
    return resp


@app.route("/")
def index():
    token = request.cookies.get(auth.SESSION_COOKIE)
    csrf_token = auth.get_csrf_token_for_session(token)
    return render_template("index.html", csrf_token=csrf_token)


@app.route("/api/health")
def api_health():
    h = monitor.get_monitor_health()
    with _state_lock:
        h["stats_samples"] = len(_stats_buffer)
    return jsonify(h)


# ---------------- MODULE 1: DEVICES ----------------

def _parse_uci_dhcp_hosts(uci_out: str):
    sections = {}
    for line in uci_out.splitlines():
        line = line.strip()
        if not line.startswith("dhcp."):
            continue
        if line.endswith("=host"):
            sec = line.split("=")[0].split(".", 1)[1]
            sections.setdefault(sec, {"section": sec, "name": "", "mac": "", "ip": ""})
        elif "." in line and "=" in line:
            left, val = line.split("=", 1)
            val = val.strip().strip("'").strip('"')
            parts = left.split(".")
            if len(parts) == 3 and parts[1] in sections:
                key = parts[2]
                if key in ("name", "mac", "ip"):
                    sections[parts[1]][key] = val.lower() if key == "mac" else _sanitize_hostname(val) if key == "name" else val
    return list(sections.values())


def _parse_assoclist(out: str, band: str):
    res = {}
    cur_mac = None
    for line in out.splitlines():
        m = re.match(r"^([0-9A-Fa-f:]{17})\s+(-?\d+)\s+dBm\s*/\s*(-?\d+)\s+dBm\s*\(SNR\s*(\d+)\)", line.strip())
        if m:
            cur_mac = m.group(1).lower()
            res[cur_mac] = {
                "band": band,
                "signal": int(m.group(2)),
                "noise": int(m.group(3)),
                "snr": int(m.group(4)),
                "rx_rate": "",
                "tx_rate": "",
            }
        elif cur_mac and line.strip().startswith("RX:"):
            rm = re.search(r"([\d.]+\s*MBit/s)", line)
            if rm:
                res[cur_mac]["rx_rate"] = rm.group(1)
        elif cur_mac and line.strip().startswith("TX:"):
            tm = re.search(r"([\d.]+\s*MBit/s)", line)
            if tm:
                res[cur_mac]["tx_rate"] = tm.group(1)
    return res


def _fetch_devices_raw():
    cmd = (
        "echo '===LEASES==='; cat /tmp/dhcp.leases 2>/dev/null; "
        "echo '===NEIGH==='; ip -4 neigh show dev br-lan 2>/dev/null; "
        "echo '===DHCP==='; uci show dhcp 2>/dev/null; "
        "echo '===W24==='; iwinfo phy0-ap0 assoclist 2>/dev/null; "
        "echo '===W5==='; iwinfo phy1-ap0 assoclist 2>/dev/null"
    )
    out, _, _ = router.exec_cmd(cmd, timeout=10)
    parts = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("===") and line.endswith("==="):
            cur = line.strip("=")
            parts[cur] = []
        elif cur:
            parts[cur].append(line)

    static_hosts = _parse_uci_dhcp_hosts("\n".join(parts.get("DHCP", [])))
    static_by_mac = {h["mac"].lower(): h for h in static_hosts if h.get("mac")}

    wifi = {}
    wifi.update(_parse_assoclist("\n".join(parts.get("W24", [])), "2.4 ГГц"))
    wifi.update(_parse_assoclist("\n".join(parts.get("W5", [])), "5 ГГц"))

    leases_by_mac = {}
    for line in parts.get("LEASES", []):
        cols = line.split()
        if len(cols) >= 4:
            mac = cols[1].lower()
            raw_host = "" if cols[3] == "*" else _sanitize_hostname(cols[3])
            leases_by_mac[mac] = {"ip": cols[2], "hostname": raw_host}

    neigh_by_mac = {}
    for line in parts.get("NEIGH", []):
        cols = line.split()
        if "lladdr" in cols:
            ip = cols[0]
            idx = cols.index("lladdr")
            if idx + 1 < len(cols):
                mac = cols[idx + 1].lower()
                state = cols[-1] if len(cols) > idx + 2 else ""
                neigh_by_mac[mac] = {"ip": ip, "state": state}

    all_macs = set(static_by_mac) | set(leases_by_mac) | set(neigh_by_mac) | set(wifi)
    devices = []
    for mac in all_macs:
        st = static_by_mac.get(mac)
        ls = leases_by_mac.get(mac)
        nb = neigh_by_mac.get(mac)
        wf = wifi.get(mac)

        ip = (nb and nb["ip"]) or (ls and ls["ip"]) or (st and st["ip"]) or ""
        name = (st and st["name"]) or (ls and ls["hostname"]) or "Неизвестное устройство"
        lan_domain = f"{st['name']}.lan" if (st and st.get("name")) else (f"{ls['hostname']}.lan" if (ls and ls.get("hostname")) else "")

        nb_state = nb["state"] if nb else ""
        online = bool(wf) or nb_state in ("REACHABLE", "DELAY", "PROBE", "STALE", "PERMANENT")
        if wf:
            band = wf["band"]
            signal = wf["signal"]
            snr = wf["snr"]
        elif online:
            band = "LAN / Кабель"
            signal = None
            snr = None
        else:
            band = "Офлайн"
            signal = None
            snr = None

        is_static = st is not None
        unknown = (not is_static) and online

        devices.append({
            "mac": mac,
            "ip": ip,
            "name": name,
            "lan_domain": lan_domain,
            "online": online,
            "band": band,
            "signal": signal,
            "snr": snr,
            "state": nb_state,
            "is_static": is_static,
            "unknown": unknown,
            "section": st["section"] if st else "",
        })

    devices.sort(key=lambda d: (not d["unknown"], not d["online"], d["ip"] or "999"))
    return devices


def _invalidate_devices_cache():
    with _devices_cache_lock:
        _devices_cache["ts"] = 0.0
        _devices_cache["data"] = None


def _fetch_devices_cached():
    now = time.time()
    with _devices_cache_lock:
        if _devices_cache["data"] is not None and (now - _devices_cache["ts"]) < DEVICES_CACHE_TTL:
            return [dict(d) for d in _devices_cache["data"]]
    devices = _fetch_devices_raw()
    monitor.sync_devices_history(devices)
    with _devices_cache_lock:
        _devices_cache["ts"] = time.time()
        _devices_cache["data"] = [dict(d) for d in devices]
    return devices


@app.route("/api/devices")
def api_devices():
    devices = _fetch_devices_cached()
    return jsonify({
        "devices": devices,
        "total": len(devices),
        "online_count": sum(1 for d in devices if d["online"]),
        "unknown_count": sum(1 for d in devices if d["unknown"]),
    })


@app.route("/api/devices/meta", methods=["POST"])
def api_devices_meta():
    body = request.get_json(silent=True) or {}
    mac = (body.get("mac") or "").strip().lower().replace("-", ":")
    if not MAC_RE.match(mac):
        return jsonify({"ok": False, "error": "Некорректный MAC-адрес"}), 400
    known = body.get("known") if "known" in body else None
    note = body.get("note") if "note" in body else None
    icon = body.get("icon") if "icon" in body else None
    updated = monitor.update_device_meta(mac, known=known, note=note, icon=icon)
    _invalidate_devices_cache()
    return jsonify({"ok": True, "meta": updated})


@app.route("/api/devices/history")
def api_devices_history():
    return jsonify(monitor.get_presence_history(limit=100))


# ---------------- MODULE 2: ROUTER STATS (5s RING BUFFER) ----------------

def _parse_proc_stat(line: str):
    cols = line.split()[1:]
    vals = [int(x) for x in cols[:8]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return total, idle


def _parse_net_dev(lines):
    stats = {}
    for line in lines:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        cols = rest.split()
        if len(cols) >= 9:
            stats[iface] = {"rx": int(cols[0]), "tx": int(cols[8])}
    return stats


def _collect_router_stats_sample():
    global _prev_cpu, _prev_net
    cmd = (
        "head -n 1 /proc/stat; "
        "echo '===MEM==='; cat /proc/meminfo | head -n 6; "
        "echo '===DF==='; df -m /overlay | tail -n 1; "
        "echo '===UP==='; cat /proc/uptime; "
        "echo '===LOAD==='; cat /proc/loadavg; "
        "echo '===NET==='; cat /proc/net/dev"
    )
    now = time.time()
    out, _, _ = router.exec_cmd(cmd, timeout=8)
    lines = out.splitlines()

    cpu_line = lines[0] if lines else ""
    cur_cpu = _parse_proc_stat(cpu_line) if cpu_line.startswith("cpu ") else (0, 0)

    sections = {}
    cur = None
    for line in lines[1:]:
        if line.startswith("===") and line.endswith("==="):
            cur = line.strip("=")
            sections[cur] = []
        elif cur:
            sections[cur].append(line)

    mem = {}
    for l in sections.get("MEM", []):
        if ":" not in l:
            continue
        k, v = l.split(":", 1)
        parts = v.strip().split()
        if parts and parts[0].isdigit():
            mem[k.strip()] = int(parts[0])
    mem_total_mb = round(mem.get("MemTotal", 0) / 1024, 1)
    mem_avail_mb = round(mem.get("MemAvailable", mem.get("MemFree", 0)) / 1024, 1)
    mem_used_mb = round(max(0.0, mem_total_mb - mem_avail_mb), 1)
    mem_pct = round((mem_used_mb / mem_total_mb * 100), 1) if mem_total_mb else 0.0

    df_cols = (sections.get("DF", [""])[0]).split()
    ov_total = int(df_cols[1]) if len(df_cols) >= 4 and df_cols[1].isdigit() else 0
    ov_used = int(df_cols[2]) if len(df_cols) >= 4 and df_cols[2].isdigit() else 0
    ov_free = int(df_cols[3]) if len(df_cols) >= 4 and df_cols[3].isdigit() else 0
    ov_pct = round((ov_used / ov_total * 100), 1) if ov_total else 0.0

    up_cols = (sections.get("UP", ["0"])[0]).split()
    up_sec = float(up_cols[0]) if up_cols else 0.0
    load_parts = (sections.get("LOAD", ["0 0 0"])[0]).split()[:3]

    net_map = _parse_net_dev(sections.get("NET", []))
    wan_cur = net_map.get("wan", {"rx": 0, "tx": 0})
    lan_cur = net_map.get("br-lan", {"rx": 0, "tx": 0})

    cpu_pct = 0.0
    wan_rx_kib_s = 0.0
    wan_tx_kib_s = 0.0
    lan_rx_kib_s = 0.0
    lan_tx_kib_s = 0.0

    with _state_lock:
        if _prev_cpu is not None:
            dt = cur_cpu[0] - _prev_cpu[0]
            di = cur_cpu[1] - _prev_cpu[1]
            if dt > 0:
                cpu_pct = round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
        _prev_cpu = cur_cpu

        if _prev_net is not None:
            prev_t, prev_wan, prev_lan = _prev_net
            dt = max(0.2, now - prev_t)
            wan_rx_delta = wan_cur["rx"] - prev_wan["rx"] if wan_cur["rx"] >= prev_wan["rx"] else 0
            wan_tx_delta = wan_cur["tx"] - prev_wan["tx"] if wan_cur["tx"] >= prev_wan["tx"] else 0
            lan_rx_delta = lan_cur["rx"] - prev_lan["rx"] if lan_cur["rx"] >= prev_lan["rx"] else 0
            lan_tx_delta = lan_cur["tx"] - prev_lan["tx"] if lan_cur["tx"] >= prev_lan["tx"] else 0
            wan_rx_kib_s = round(wan_rx_delta / dt / 1024.0, 1)
            wan_tx_kib_s = round(wan_tx_delta / dt / 1024.0, 1)
            lan_rx_kib_s = round(lan_rx_delta / dt / 1024.0, 1)
            lan_tx_kib_s = round(lan_tx_delta / dt / 1024.0, 1)
        _prev_net = (now, wan_cur, lan_cur)

        days = int(up_sec // 86400)
        hours = int((up_sec % 86400) // 3600)
        mins = int((up_sec % 3600) // 60)
        uptime_str = f"{days}д {hours}ч {mins}м" if days else f"{hours}ч {mins}м"

        sample = {
            "cpu_pct": cpu_pct,
            "mem_used_mb": mem_used_mb,
            "mem_total_mb": mem_total_mb,
            "mem_pct": mem_pct,
            "overlay_used_mb": ov_used,
            "overlay_free_mb": ov_free,
            "overlay_total_mb": ov_total,
            "overlay_pct": ov_pct,
            "uptime_sec": int(up_sec),
            "uptime_str": uptime_str,
            "loadavg": load_parts,
            "wan_rx_kib_s": wan_rx_kib_s,
            "wan_tx_kib_s": wan_tx_kib_s,
            "lan_rx_kib_s": lan_rx_kib_s,
            "lan_tx_kib_s": lan_tx_kib_s,
            "wan_rx_kbps": wan_rx_kib_s,
            "wan_tx_kbps": wan_tx_kib_s,
            "lan_rx_kbps": lan_rx_kib_s,
            "lan_tx_kbps": lan_tx_kib_s,
            "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
            "ts": now,
        }
        _stats_buffer.append(sample)
        return sample


def _start_stats_collector():
    global _stats_thread_started
    if _stats_thread_started:
        return
    _stats_thread_started = True

    def _loop():
        while True:
            try:
                _collect_router_stats_sample()
            except Exception as e:
                logger.warning("Stats collector poll failed: %s", type(e).__name__)
            time.sleep(5)

    threading.Thread(target=_loop, name="RouterStatsCollector", daemon=True).start()


@app.route("/api/router/stats")
def api_router_stats():
    with _state_lock:
        latest = _stats_buffer[-1] if _stats_buffer else None
        history = list(_stats_buffer)[-24:]
    if latest is None or (time.time() - latest.get("ts", 0)) > 15:
        latest = _collect_router_stats_sample()
        with _state_lock:
            history = list(_stats_buffer)[-24:]
    resp = dict(latest)
    resp["history"] = [
        {
            "timestamp": s["timestamp"],
            "cpu_pct": s["cpu_pct"],
            "mem_pct": s["mem_pct"],
            "wan_rx_kib_s": s["wan_rx_kib_s"],
            "wan_tx_kib_s": s["wan_tx_kib_s"],
        }
        for s in history
    ]
    resp["health"] = monitor.get_monitor_health()
    return jsonify(resp)


# ---------------- MODULE 3: PODKOP (VPN) ----------------

@app.route("/api/podkop/status")
def api_podkop_status():
    cmd = (
        "echo '===PID==='; pgrep sing-box 2>/dev/null; "
        "echo '===TYPE==='; uci -q get podkop.main.connection_type; "
        "echo '===COMM==='; uci -q get podkop.main.community_lists; "
        "echo '===DOMAINS==='; uci -q get podkop.main.user_domains"
    )
    out, _, _ = router.exec_cmd(cmd, timeout=8)
    sec = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("===") and line.endswith("==="):
            cur = line.strip("=")
            sec[cur] = []
        elif cur:
            sec[cur].append(line.strip())

    pids = [p for p in sec.get("PID", []) if p.isdigit()]
    conn_type = (sec.get("TYPE", [""])[0]) if sec.get("TYPE") else "proxy"
    community = " ".join(sec.get("COMM", [])).split()
    user_domains = " ".join(sec.get("DOMAINS", [])).split()

    return jsonify({
        "running": len(pids) > 0,
        "pids": pids,
        "connection_type": conn_type,
        "community_lists": community,
        "user_domains": user_domains,
    })


@app.route("/api/podkop/check", methods=["POST"])
def api_podkop_check():
    domain = ((request.get_json(silent=True) or {}).get("domain") or "").strip().lower()
    if not DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректное доменное имя"}), 400

    out, _, _ = router.exec_cmd(f"nslookup {shlex.quote(domain)} 127.0.0.1 2>&1", timeout=8)
    ips = re.findall(r"Address(?:\s+\d+)?:\s*([0-9a-fA-F.:]+)", out)
    answer_ips = [ip for ip in ips[1:] if ip not in ("127.0.0.1", "::1")] if len(ips) > 1 else []

    if any(ip.startswith("198.18.") for ip in answer_ips):
        route = "vpn"
        label = "Через VPN (Podkop)"
    elif "NXDOMAIN" in out or "Non-existent" in out or not answer_ips or all(ip in ("0.0.0.0", "::") for ip in answer_ips):
        route = "blocked"
        label = "Заблокирован / NXDOMAIN"
    else:
        route = "direct"
        label = "Напрямую (без VPN)"

    return jsonify({
        "domain": domain,
        "route": route,
        "label": label,
        "ips": answer_ips,
        "raw": out.strip(),
    })


@app.route("/api/podkop/domains", methods=["POST"])
def api_podkop_domains():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    domain = (body.get("domain") or "").strip().lower()
    if action not in ("add", "remove") or not DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректные параметры"}), 400

    op = "add_list" if action == "add" else "del_list"
    arg = shlex.quote(f"podkop.main.user_domains={domain}")
    cmd = f"uci {op} {arg} && uci commit podkop && /etc/init.d/podkop reload 2>&1"
    out, err, code = router.exec_cmd(cmd, timeout=20, slow=True)
    return jsonify({"ok": code == 0, "domain": domain, "action": action, "output": (out + err).strip()})


# ---------------- MODULE 4: ADBLOCK-FAST & INTERCEPT-DNS ----------------

def _auto_resume_adblock():
    global _adblock_paused_until, _adblock_pause_timer
    try:
        router.exec_cmd("/etc/init.d/adblock-fast start 2>&1", timeout=25, slow=True)
    except Exception:
        logger.exception("Auto-resume adblock-fast failed")
    with _state_lock:
        _adblock_paused_until = 0
        _adblock_pause_timer = None


@app.route("/api/adblock/status")
def api_adblock_status():
    cmd = (
        "echo '===STAT==='; /etc/init.d/adblock-fast status 2>&1; "
        "echo '===EN==='; uci -q get adblock-fast.config.enabled; "
        "echo '===ALLOW==='; uci -q get adblock-fast.config.allowed_domain; "
        "echo '===BLOCK==='; uci -q get adblock-fast.config.blocked_domain; "
        "echo '===INT_EN==='; uci -q get firewall.intercept_dns.enabled; "
        "echo '===NFT==='; nft list chain inet fw4 dstnat_lan 2>&1"
    )
    out, _, _ = router.exec_cmd(cmd, timeout=10)
    sec = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("===") and line.endswith("==="):
            cur = line.strip("=")
            sec[cur] = []
        elif cur:
            sec[cur].append(line)

    stat_text = strip_ansi("\n".join(sec.get("STAT", [])))
    m_cnt = re.search(r"blocking\s+(\d+)\s+domains", stat_text)
    blocked_count = int(m_cnt.group(1)) if m_cnt else 0
    adblock_active = "is blocking" in stat_text

    allowed = " ".join(sec.get("ALLOW", [])).split()
    blocked = " ".join(sec.get("BLOCK", [])).split()
    intercept_enabled = ("".join(sec.get("INT_EN", [])).strip() == "1")

    nft_text = "\n".join(sec.get("NFT", []))
    tcp_pkts = tcp_bytes = udp_pkts = udp_bytes = 0
    m_tcp = re.search(r"tcp dport 53 counter packets (\d+) bytes (\d+)", nft_text)
    if m_tcp:
        tcp_pkts, tcp_bytes = int(m_tcp.group(1)), int(m_tcp.group(2))
    m_udp = re.search(r"udp dport 53 counter packets (\d+) bytes (\d+)", nft_text)
    if m_udp:
        udp_pkts, udp_bytes = int(m_udp.group(1)), int(m_udp.group(2))

    with _state_lock:
        paused_remaining = max(0, int(_adblock_paused_until - time.time()))

    return jsonify({
        "adblock_active": adblock_active,
        "blocked_count": blocked_count,
        "status_line": stat_text.splitlines()[0] if stat_text else "",
        "paused_remaining_sec": paused_remaining,
        "allowed_domains": allowed,
        "blocked_domains": blocked,
        "intercept_enabled": intercept_enabled,
        "intercept_tcp_packets": tcp_pkts,
        "intercept_tcp_bytes": tcp_bytes,
        "intercept_udp_packets": udp_pkts,
        "intercept_udp_bytes": udp_bytes,
        "intercept_total_packets": tcp_pkts + udp_pkts,
    })


@app.route("/api/adblock/pause", methods=["POST"])
def api_adblock_pause():
    global _adblock_pause_timer, _adblock_paused_until
    try:
        minutes = int((request.get_json(silent=True) or {}).get("minutes", 15))
    except (TypeError, ValueError):
        minutes = 15
    minutes = max(1, min(60, minutes))
    out, err, code = router.exec_cmd("/etc/init.d/adblock-fast stop 2>&1", timeout=20, slow=True)
    with _state_lock:
        if _adblock_pause_timer:
            _adblock_pause_timer.cancel()
        _adblock_paused_until = time.time() + minutes * 60
        _adblock_pause_timer = threading.Timer(minutes * 60, _auto_resume_adblock)
        _adblock_pause_timer.daemon = True
        _adblock_pause_timer.start()
    return jsonify({"ok": code == 0, "paused_minutes": minutes, "output": strip_ansi(out + err).strip()})


@app.route("/api/adblock/resume", methods=["POST"])
def api_adblock_resume():
    global _adblock_pause_timer, _adblock_paused_until
    with _state_lock:
        if _adblock_pause_timer:
            _adblock_pause_timer.cancel()
            _adblock_pause_timer = None
        _adblock_paused_until = 0
    out, err, code = router.exec_cmd("/etc/init.d/adblock-fast start 2>&1", timeout=25, slow=True)
    return jsonify({"ok": code == 0, "output": strip_ansi(out + err).strip()})


@app.route("/api/adblock/intercept", methods=["POST"])
def api_adblock_intercept():
    enabled = bool((request.get_json(silent=True) or {}).get("enabled", True))
    val = "1" if enabled else "0"
    arg = shlex.quote(f"firewall.intercept_dns.enabled={val}")
    cmd = f"uci set {arg} && uci commit firewall && /etc/init.d/firewall reload 2>&1"
    out, err, code = router.exec_cmd(cmd, timeout=15, slow=True)
    return jsonify({"ok": code == 0, "enabled": enabled, "output": (out + err).strip()})


@app.route("/api/adblock/list", methods=["POST"])
def api_adblock_list():
    body = request.get_json(silent=True) or {}
    list_type = body.get("list_type")
    action = body.get("action")
    domain = (body.get("domain") or "").strip().lower()
    if list_type not in ("allowed", "blocked") or action not in ("add", "remove") or not DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректные параметры"}), 400
    opt = "allowed_domain" if list_type == "allowed" else "blocked_domain"
    op = "add_list" if action == "add" else "del_list"
    arg = shlex.quote(f"adblock-fast.config.{opt}={domain}")
    cmd = f"uci {op} {arg} && uci commit adblock-fast && /etc/init.d/adblock-fast reload 2>&1"
    out, err, code = router.exec_cmd(cmd, timeout=25, slow=True)
    return jsonify({"ok": code == 0, "output": strip_ansi(out + err).strip()})


# ---------------- MODULE 5: SERVICE TILES ----------------

@app.route("/api/services")
def api_services():
    dcfg = load_devices_config()
    router_ip = dcfg["router"]["ip"]
    j_ips = dcfg["jarvis"]["ips"]
    j_port = dcfg["jarvis"].get("http_port", 8080)
    printer_ip = dcfg["printer"]["ip"]
    obmen = dcfg["obmen"]
    lg_ip = dcfg["lg"]["ips"][0]
    sam_ip = dcfg["samsung"]["ips"][0]

    def check_all():
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            f_router = ex.submit(tcp_check, router_ip, 80, 1.2)
            f_j0 = ex.submit(tcp_check, j_ips[0], j_port, 1.2)
            f_j1 = ex.submit(tcp_check, j_ips[1], j_port, 1.2) if len(j_ips) > 1 else None
            f_printer = ex.submit(tcp_check, printer_ip, 80, 1.2)
            f_smb = ex.submit(tcp_check, obmen["host"], obmen["port"], 0.8)
            f_lg_tcp = ex.submit(tcp_check, lg_ip, 3000, 1.0)
            f_lg_ping = ex.submit(ping_once_ms, lg_ip, 900)
            f_sam_tcp = ex.submit(tcp_check, sam_ip, 8001, 1.0)
            f_sam_ping = ex.submit(ping_once_ms, sam_ip, 900)

            j0 = f_j0.result()
            j1 = f_j1.result() if f_j1 else False
            jarvis_online = j0 or j1
            jarvis_url = f"http://{dcfg['jarvis']['domain']}:{j_port}/" if j0 else (f"http://{j_ips[1]}:{j_port}/" if j1 else f"http://{dcfg['jarvis']['domain']}:{j_port}/")
            jarvis_note = f"{dcfg['jarvis']['domain']} ({j_ips[0]})" if j0 else (f"Временный IP {j_ips[1]}" if j1 else "Офлайн")

            lg_online = f_lg_tcp.result() or (f_lg_ping.result() is not None)
            sam_online = f_sam_tcp.result() or (f_sam_ping.result() is not None)

            return [
                {
                    "id": "router",
                    "name": "Роутер LuCI",
                    "subtitle": f"{dcfg['router']['name']} · {dcfg['router']['domain']}",
                    "url": f"http://{router_ip}/",
                    "online": f_router.result(),
                    "icon": "router",
                },
                {
                    "id": "jarvis",
                    "name": "Джарвис",
                    "subtitle": jarvis_note,
                    "url": jarvis_url,
                    "online": jarvis_online,
                    "icon": "speaker",
                },
                {
                    "id": "printer",
                    "name": dcfg["printer"]["name"],
                    "subtitle": f"{dcfg['printer']['domain']} · {printer_ip}",
                    "url": f"http://{printer_ip}/",
                    "online": f_printer.result(),
                    "icon": "printer",
                },
                {
                    "id": "obmen",
                    "name": "Общая папка & DLNA",
                    "subtitle": obmen["unc"],
                    "url": obmen["url"],
                    "copy_text": obmen["unc"],
                    "online": f_smb.result(),
                    "icon": "folder",
                },
                {
                    "id": "lgtv",
                    "name": "LG TV",
                    "subtitle": f"{dcfg['lg']['domain']} · {lg_ip}",
                    "url": f"http://{dcfg['lg']['domain']}:3000/",
                    "online": lg_online,
                    "icon": "tv",
                },
                {
                    "id": "samsungtv",
                    "name": "Samsung TV",
                    "subtitle": f"{dcfg['samsung']['domain']} · {sam_ip}",
                    "url": f"http://{dcfg['samsung']['domain']}:8001/api/v2/",
                    "online": sam_online,
                    "icon": "tv",
                },
            ]

    return jsonify({"services": check_all()})


# ---------------- MODULE 6: DEVICE CONTROLS ----------------

def _get_print_queue_count():
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Printer | Where-Object {$_.Name -like '*Pantum*'} | ForEach-Object { Get-PrintJob -PrinterName $_.Name -ErrorAction SilentlyContinue } | Measure-Object).Count"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        txt = (res.stdout or "").strip()
        return int(txt) if txt.isdigit() else 0
    except Exception:
        return 0


@app.route("/api/actions/status")
def api_actions_status():
    dcfg = load_devices_config()
    pc_ip = dcfg["pc"]["ip"]
    pc_mac = dcfg["pc"]["mac"]
    j_ips = dcfg["jarvis"]["ips"]
    j_http = dcfg["jarvis"].get("http_port", 8080)
    j_adb = dcfg["jarvis"].get("adb_port", 5555)
    printer_ip = dcfg["printer"]["ip"]
    lg_ip = dcfg["lg"]["ips"][0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        f_pc = ex.submit(ping_once_ms, pc_ip, 1000)
        f_j0 = ex.submit(tcp_check, j_ips[0], j_http, 1.0)
        f_j1 = ex.submit(tcp_check, j_ips[1], j_http, 1.0) if len(j_ips) > 1 else None
        f_j0_adb = ex.submit(tcp_check, j_ips[0], j_adb, 1.0)
        f_j1_adb = ex.submit(tcp_check, j_ips[1], j_adb, 1.0) if len(j_ips) > 1 else None
        f_p9100 = ex.submit(tcp_check, printer_ip, 9100, 1.0)
        f_p80 = ex.submit(tcp_check, printer_ip, 80, 1.0)
        f_pq = ex.submit(_get_print_queue_count)
        f_lg = ex.submit(ping_once_ms, lg_ip, 1000)

        j0_ok = f_j0.result() or f_j0_adb.result()
        j1_ok = (f_j1.result() if f_j1 else False) or (f_j1_adb.result() if f_j1_adb else False)
        jarvis_ip = j_ips[0] if j0_ok else (j_ips[1] if j1_ok and len(j_ips) > 1 else None)
        return jsonify({
            "pc": {"online": f_pc.result() is not None, "ping_ms": f_pc.result(), "mac": pc_mac, "ip": pc_ip},
            "jarvis": {
                "online": jarvis_ip is not None,
                "ip": jarvis_ip,
                "adb_ready": f_j0_adb.result() or (f_j1_adb.result() if f_j1_adb else False),
                "adb_installed": os.path.exists(ADB_EXE),
            },
            "printer": {
                "online": f_p9100.result() or f_p80.result(),
                "port_9100": f_p9100.result(),
                "ews_80": f_p80.result(),
                "queue_count": f_pq.result(),
            },
            "lgtv": {"online": f_lg.result() is not None, "ping_ms": f_lg.result(), "ip": lg_ip},
        })


@app.route("/api/actions/wol", methods=["POST"])
def api_actions_wol():
    dcfg = load_devices_config()
    mac = ((request.get_json(silent=True) or {}).get("mac") or dcfg["pc"]["mac"]).strip()
    if not MAC_RE.match(mac):
        return jsonify({"error": "Некорректный MAC-адрес"}), 400
    tv_control.send_wol(mac)
    return jsonify({"ok": True, "message": f"Магический пакет WoL отправлен на {mac}"})


@app.route("/api/actions/jarvis/reboot", methods=["POST"])
def api_actions_jarvis_reboot():
    if not os.path.exists(ADB_EXE):
        return jsonify({"ok": False, "error": "adb.exe не найден"}), 500
    dcfg = load_devices_config()
    j_ips = dcfg["jarvis"]["ips"]
    j_adb = dcfg["jarvis"].get("adb_port", 5555)
    target_ip = next((ip for ip in j_ips if tcp_check(ip, j_adb, 1.0)), None)
    if not target_ip:
        return jsonify({"ok": False, "error": "Колонка Джарвис недоступна по ADB (порт 5555)"}), 400
    addr = f"{target_ip}:{j_adb}"
    r1 = subprocess.run([ADB_EXE, "connect", addr], capture_output=True, text=True, timeout=6, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    r2 = subprocess.run([ADB_EXE, "-s", addr, "reboot"], capture_output=True, text=True, timeout=6, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return jsonify({"ok": r2.returncode == 0, "target": addr, "output": (r1.stdout + "\n" + r2.stdout + r2.stderr).strip()})


# ---------------- MODULE 7: PING MONITOR & SPEEDTEST ----------------

@app.route("/api/net/ping")
def api_net_ping():
    dcfg = load_devices_config()
    targets = [
        ("router", "Роутер", dcfg["router"]["ip"]),
        ("isp", dcfg["isp_gateway"]["label"], dcfg["isp_gateway"]["ip"]),
        ("ya", "ya.ru", "ya.ru"),
        ("cf", "1.1.1.1", "1.1.1.1"),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {k: ex.submit(ping_once_ms, host, 1500) for k, _, host in targets}
        results = {}
        for k, label, host in targets:
            results[k] = {"label": label, "host": host, "ms": futs[k].result()}
    return jsonify({"timestamp": datetime.datetime.now().strftime("%H:%M:%S"), "results": results})


def _load_speedtest_history():
    if not os.path.exists(SPEEDTEST_FILE):
        return []
    try:
        with open(SPEEDTEST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


@app.route("/api/net/speedtest/history")
def api_speedtest_history():
    return jsonify({"history": _load_speedtest_history()})


@app.route("/api/net/speedtest", methods=["POST"])
def api_speedtest_run():
    if not _speedtest_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "Замер скорости уже выполняется, дождитесь завершения"}), 409
    try:
        ping_ms = ping_once_ms("1.1.1.1", 1500)

        dl_bytes = 0
        t0 = time.perf_counter()
        with requests.get("https://speed.cloudflare.com/__down?bytes=25000000", stream=True, timeout=25) as r:
            r.raise_for_status()
            for chunk in r.iter_content(chunk_size=131072):
                dl_bytes += len(chunk)
        dl_sec = max(0.05, time.perf_counter() - t0)
        dl_mbps = round((dl_bytes * 8) / dl_sec / 1_000_000, 2)

        payload = os.urandom(5 * 1024 * 1024)
        t1 = time.perf_counter()
        ur = requests.post("https://speed.cloudflare.com/__up", data=payload, timeout=25)
        ur.raise_for_status()
        ul_sec = max(0.05, time.perf_counter() - t1)
        ul_mbps = round((len(payload) * 8) / ul_sec / 1_000_000, 2)

        entry = {
            "timestamp": datetime.datetime.now().strftime("%d.%m %H:%M"),
            "iso": datetime.datetime.now().isoformat(timespec="seconds"),
            "ping_ms": ping_ms,
            "download_mbps": dl_mbps,
            "upload_mbps": ul_mbps,
        }
        history = _load_speedtest_history()
        history.append(entry)
        history = history[-30:]
        write_json_atomic(SPEEDTEST_FILE, history)
        return jsonify({"ok": True, "result": entry, "history": history})
    except requests.RequestException as e:
        logger.warning("Speedtest network error: %s", type(e).__name__)
        return jsonify({"ok": False, "error": f"Ошибка сети при замере скорости ({type(e).__name__})"}), 502
    finally:
        _speedtest_lock.release()


# ---------------- MODULE 8: STATIC DHCP & .LAN ----------------

@app.route("/api/dhcp/static", methods=["GET", "POST"])
def api_dhcp_static():
    if request.method == "GET":
        out, _, _ = router.exec_cmd("uci show dhcp 2>/dev/null", timeout=8)
        hosts = _parse_uci_dhcp_hosts(out)
        return jsonify({"hosts": hosts})

    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    mac = (body.get("mac") or "").strip().lower().replace("-", ":")
    ip = (body.get("ip") or "").strip()
    overwrite = bool(body.get("overwrite", False))

    if not re.match(r"^[a-zA-Z0-9_-]{1,32}$", name):
        return jsonify({"error": "Имя должно содержать только латиницу, цифры, - или _"}), 400
    if not MAC_RE.match(mac):
        return jsonify({"error": "Некорректный MAC-адрес"}), 400
    if not IPV4_RE.match(ip) or not ip.startswith("192.168.1."):
        return jsonify({"error": "IP должен быть из подсети 192.168.1.x"}), 400
    last_octet = int(ip.rsplit(".", 1)[1])
    if last_octet in (0, 1, 255):
        return jsonify({"error": "Нельзя назначать сетевой адрес (.0), шлюз (.1) или broadcast (.255)"}), 400

    sec = re.sub(r"[^a-zA-Z0-9_]", "_", name.lower())
    if not UCI_SEC_RE.match(sec):
        return jsonify({"error": "Некорректное имя секции"}), 400

    if not overwrite:
        existing_out, _, _ = router.exec_cmd(f"uci -q get {shlex.quote(f'dhcp.{sec}')}", timeout=6)
        if existing_out.strip() == "host":
            return jsonify({"ok": False, "error": f"Запись '{sec}' уже существует (передайте overwrite=true для перезаписи)"}), 409

    cmd = (
        f"uci set {shlex.quote(f'dhcp.{sec}=host')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.name={name}')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.mac={mac}')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.ip={ip}')} && "
        f"uci commit dhcp && /etc/init.d/dnsmasq reload 2>&1"
    )
    out, err, code = router.exec_cmd(cmd, timeout=12, slow=True)
    _invalidate_devices_cache()
    return jsonify({"ok": code == 0, "section": sec, "output": (out + err).strip()})


@app.route("/api/dhcp/static/<section>", methods=["DELETE"])
def api_dhcp_static_delete(section):
    if not UCI_SEC_RE.match(section):
        return jsonify({"error": "Некорректное имя секции"}), 400
    sec_ref = shlex.quote(f"dhcp.{section}")
    check, _, _ = router.exec_cmd(f"uci -q get {sec_ref}", timeout=6)
    if check.strip() != "host":
        return jsonify({"error": "Секция не найдена"}), 404
    out, err, code = router.exec_cmd(f"uci delete {sec_ref} && uci commit dhcp && /etc/init.d/dnsmasq reload 2>&1", timeout=12, slow=True)
    _invalidate_devices_cache()
    return jsonify({"ok": code == 0, "output": (out + err).strip()})


# ---------------- MODULE 9: BACKUPS CENTER ----------------

def _get_next_backup_run():
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-ScheduledTaskInfo -TaskName 'AX3000T_Weekly_Backup' -ErrorAction SilentlyContinue).NextRunTime.ToString('dd.MM.yyyy HH:mm')"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return (res.stdout or "").strip() or "Не запланировано"
    except Exception:
        return "Неизвестно"


def _verify_backup_sha256(fpath: str):
    sidecar = fpath + ".sha256"
    if not os.path.isfile(sidecar):
        return None, None
    try:
        with open(sidecar, "r", encoding="utf-8") as f:
            expected = (f.read().strip().split() or [""])[0].lower()
        h = hashlib.sha256()
        with open(fpath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        actual = h.hexdigest().lower()
        return actual[:12], (actual == expected)
    except Exception:
        return None, False


@app.route("/api/backups")
def api_backups():
    files = []
    if os.path.isdir(BACKUPS_DIR):
        for fname in os.listdir(BACKUPS_DIR):
            if not fname.endswith(".tar.gz"):
                continue
            fpath = os.path.join(BACKUPS_DIR, fname)
            if os.path.isfile(fpath):
                st = os.stat(fpath)
                sha_short, sha_ok = _verify_backup_sha256(fpath)
                files.append({
                    "name": fname,
                    "size_kb": round(st.st_size / 1024, 1),
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "ts": st.st_mtime,
                    "sha256": sha_short,
                    "sha256_ok": sha_ok,
                })
    files.sort(key=lambda x: x["ts"], reverse=True)
    return jsonify({
        "backups": files,
        "next_run": _get_next_backup_run(),
        "directory": BACKUPS_DIR,
    })


@app.route("/api/backups/run", methods=["POST"])
def api_backups_run():
    if not os.path.exists(BACKUP_SCRIPT):
        return jsonify({"ok": False, "error": "Скрипт backup_router.py не найден"}), 500
    res = subprocess.run(
        [sys.executable, BACKUP_SCRIPT],
        capture_output=True,
        text=True,
        timeout=70,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return jsonify({"ok": res.returncode == 0, "output": (res.stdout + res.stderr).strip()})


@app.route("/api/backups/download/<path:filename>")
def api_backups_download(filename):
    safe = os.path.basename(filename)
    if safe != filename or not safe.endswith(".tar.gz") or not re.match(r"^[a-zA-Z0-9._-]+\.tar\.gz$", safe):
        return jsonify({"error": "Недопустимое имя файла"}), 400
    full = os.path.join(BACKUPS_DIR, safe)
    if not os.path.isfile(full):
        return jsonify({"error": "Файл не найден"}), 404
    return send_from_directory(BACKUPS_DIR, safe, as_attachment=True)


# ---------------- MODULE 10: DIAGNOSTICS & LOGS ----------------

@app.route("/api/diag/ping", methods=["POST"])
def api_diag_ping():
    target = ((request.get_json(silent=True) or {}).get("target") or "").strip()
    if not HOST_RE.match(target):
        return jsonify({"error": "Некорректный адрес"}), 400
    res = subprocess.run(
        ["ping", "-n", "4", "-w", "1500", target],
        capture_output=True,
        timeout=12,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    out = _decode_win(res.stdout or res.stderr or b"").strip()
    return jsonify({"ok": res.returncode == 0, "output": out})


@app.route("/api/diag/nslookup", methods=["POST"])
def api_diag_nslookup():
    body = request.get_json(silent=True) or {}
    domain = (body.get("domain") or "").strip()
    router_ip = (load_devices_config().get("router", {}).get("ip") or "192.168.1.1").strip()
    dns = (body.get("dns") or "router").strip()
    if dns == "router":
        dns = router_ip
    if not HOST_RE.match(domain):
        return jsonify({"error": "Некорректный домен"}), 400
    if dns not in (router_ip, "192.168.1.1", "8.8.8.8", "1.1.1.1"):
        return jsonify({"error": "Недопустимый DNS-сервер"}), 400
    res = subprocess.run(
        ["nslookup", domain, dns],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return jsonify({"ok": True, "domain": domain, "dns": dns, "output": (res.stdout + "\n" + res.stderr).strip()})


@app.route("/api/logs")
def api_logs():
    flt = (request.args.get("filter") or "all").strip().lower()
    out, _, _ = router.exec_cmd("logread -l 120 2>/dev/null", timeout=8)
    lines = out.splitlines()
    if flt == "dnsmasq":
        lines = [l for l in lines if "dnsmasq" in l.lower()]
    elif flt == "podkop":
        lines = [l for l in lines if any(k in l.lower() for k in ("podkop", "sing-box"))]
    elif flt == "wifi":
        lines = [l for l in lines if any(k in l.lower() for k in ("hostapd", "wifi", "wlan", "phy0", "phy1", "mt79"))]
    return jsonify({"filter": flt, "lines": lines[-100:]})


@app.route("/api/router/wifi-reload", methods=["POST"])
def api_router_wifi_reload():
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify({"error": "Требуется подтверждение"}), 400
    out, err, code = router.exec_cmd("wifi reload 2>&1", timeout=15, slow=True)
    return jsonify({"ok": code == 0, "output": (out + err).strip() or "Wi-Fi перезагружается"})


@app.route("/api/router/reboot", methods=["POST"])
def api_router_reboot():
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify({"error": "Требуется подтверждение"}), 400
    try:
        router.exec_cmd("reboot >/dev/null 2>&1 &", timeout=5, slow=True)
    except Exception:
        pass
    return jsonify({"ok": True, "message": "Команда перезагрузки отправлена на роутер AX3000T"})


# ---------------- UPGRADE 4: INTERACTIVE LAN TOPOLOGY ----------------

@app.route("/api/topology")
def api_topology():
    dcfg = load_devices_config()
    r_ip = dcfg["router"]["ip"]
    r_name = dcfg["router"]["name"]
    devices = _fetch_devices_cached()

    nodes = [
        {"id": "internet", "label": "Интернет\n(WAN)", "group": "internet", "level": 0, "title": "Внешняя сеть (WAN)"},
        {"id": "router", "label": f"{r_name}\n{r_ip}", "group": "router", "level": 1, "title": f"Роутер OpenWrt {r_name} ({dcfg['router']['domain']})"},
        {"id": "band_5g", "label": "Wi-Fi 5 ГГц\nhome144", "group": "band", "level": 2, "title": "Беспроводная сеть 5 ГГц (phy1-ap0)"},
        {"id": "band_24g", "label": "Wi-Fi 2.4 ГГц\nhome144", "group": "band", "level": 2, "title": "Беспроводная сеть 2.4 ГГц (phy0-ap0)"},
        {"id": "band_lan", "label": "LAN / Кабель", "group": "band", "level": 2, "title": "Проводные устройства (br-lan)"},
    ]
    edges = [
        {"from": "internet", "to": "router"},
        {"from": "router", "to": "band_5g"},
        {"from": "router", "to": "band_24g"},
        {"from": "router", "to": "band_lan"},
    ]

    for d in devices:
        nid = "dev_" + d["mac"].replace(":", "")
        if d["band"] == "5 ГГц":
            parent = "band_5g"
        elif d["band"] == "2.4 ГГц":
            parent = "band_24g"
        else:
            parent = "band_lan"

        grp = "unknown" if d["unknown"] else ("online" if d["online"] else "offline")
        sig = f" ({d['signal']} dBm)" if d.get("signal") is not None else ""
        icon_prefix = f"{d['icon']} " if d.get("icon") else ""
        label = f"{icon_prefix}{d['name']}\n{d['ip'] or d['mac']}"
        tooltip = (
            f"Имя: {d['name']}\n"
            f".lan: {d['lan_domain'] or '—'}\n"
            f"IP: {d['ip'] or '—'}\n"
            f"MAC: {d['mac']}\n"
            f"Производитель: {d.get('vendor', '—')}\n"
            f"Канал: {d['band']}{sig}\n"
            f"Заметка: {d.get('note') or '—'}\n"
            f"Статус: {'Новое / неизвестное' if d['unknown'] else ('Онлайн' if d['online'] else 'Офлайн')}"
        )
        nodes.append({
            "id": nid,
            "label": label,
            "group": grp,
            "level": 3,
            "title": tooltip,
            "meta": d,
        })
        edges.append({"from": parent, "to": nid, "dashes": not d["online"]})

    return jsonify({"nodes": nodes, "edges": edges})


# ---------------- UPGRADE 1: LG WEBOS TV ----------------

@app.route("/api/tv/lg/status")
def api_tv_lg_status():
    return jsonify(tv_control.lg_status())


@app.route("/api/tv/lg/pair", methods=["POST"])
def api_tv_lg_pair():
    ok, msg = tv_control.lg_pair()
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/tv/lg/wol", methods=["POST"])
def api_tv_lg_wol():
    ok, res = tv_control.lg_command("wol")
    return jsonify({"ok": ok, **res})


@app.route("/api/tv/lg/power-off", methods=["POST"])
def api_tv_lg_power_off():
    ok, res = tv_control.lg_command("power_off")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/volume", methods=["POST"])
def api_tv_lg_volume():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    if action not in ("vol_up", "vol_down", "mute", "ch_up", "ch_down"):
        return jsonify({"ok": False, "error": "Неизвестное действие громкости"}), 400
    ok, res = tv_control.lg_command(action, body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/toast", methods=["POST"])
def api_tv_lg_toast():
    body = request.get_json(silent=True) or {}
    ok, res = tv_control.lg_command("toast", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/inputs")
def api_tv_lg_inputs():
    ok, res = tv_control.lg_command("inputs")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/input", methods=["POST"])
def api_tv_lg_set_input():
    body = request.get_json(silent=True) or {}
    ok, res = tv_control.lg_command("set_input", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/apps")
def api_tv_lg_apps():
    ok, res = tv_control.lg_command("apps")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/lg/launch", methods=["POST"])
def api_tv_lg_launch():
    body = request.get_json(silent=True) or {}
    ok, res = tv_control.lg_command("launch_app", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


# ---------------- UPGRADE 2: SAMSUNG TV (UE40H6410) ----------------

@app.route("/api/tv/samsung/status")
def api_tv_samsung_status():
    return jsonify(tv_control.samsung_status())


@app.route("/api/tv/samsung/key", methods=["POST"])
def api_tv_samsung_key():
    key = ((request.get_json(silent=True) or {}).get("key") or "").strip().upper()
    ok, res = tv_control.samsung_send_key(key)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@app.route("/api/tv/samsung/config", methods=["POST"])
def api_tv_samsung_config():
    body = request.get_json(silent=True) or {}
    ok, msg = tv_control.samsung_update_config(body.get("samsung_token", ""), body.get("samsung_session_id", ""))
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


# ---------------- UPGRADE 5: TELEGRAM NOTIFICATIONS ----------------

@app.route("/api/notifications/config", methods=["GET", "POST"])
def api_notifications_config():
    if request.method == "GET":
        return jsonify(monitor.get_notif_config_masked())
    body = request.get_json(silent=True) or {}
    cfg = monitor.update_notif_config(body)
    return jsonify({"ok": True, "config": cfg})


@app.route("/api/notifications/test", methods=["POST"])
def api_notifications_test():
    ok, msg = monitor.send_telegram(
        "✅ <b>Тест уведомлений Домашней сети</b>\nПанель AX3000T успешно подключена к Telegram!",
        category="test",
        force=True,
    )
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/notifications/log")
def api_notifications_log():
    return jsonify(monitor.get_notif_log())


def _is_podkop_running():
    """3-state check: 'running', 'stopped', or 'ssh_error'."""
    try:
        out, _, _ = router.exec_cmd("pgrep sing-box 2>/dev/null", timeout=5)
        return "running" if any(l.strip().isdigit() for l in out.splitlines()) else "stopped"
    except Exception:
        logger.warning("Podkop status check failed due to SSH error")
        return "ssh_error"


def start_background_services():
    monitor.init_db()
    monitor.start_monitor(_fetch_devices_raw, _is_podkop_running)
    _start_stats_collector()


if __name__ == "__main__":
    if not acquire_single_instance_mutex():
        logger.info("Panel already running (single-instance mutex held); exiting duplicate instance.")
        sys.exit(0)
    auth.ensure_auth_initialized()
    start_background_services()
    from waitress import serve
    serve(app, host="0.0.0.0", port=8090, threads=12)
