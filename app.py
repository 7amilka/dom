from collections import deque
import datetime
import os
import re
import socket
import subprocess
import sys
import threading
import time
from flask import (
    Flask,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from urllib.parse import urlparse
from werkzeug.exceptions import HTTPException

from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import paths
from common import (
    acquire_single_instance_mutex,
    load_devices_config as load_devices_config,
    setup_logging,
    write_json_atomic as write_json_atomic,
)
import auth
from router_client import RouterUnavailableError, router
from services.snapshots import SnapshotManager
import tv_control as tv_control
import monitor

BASE_DIR = str(paths.PROJECT_DIR)
BACKUPS_DIR = str(paths.BACKUPS_DIR)
BACKUP_SCRIPT = str(paths.BACKUP_SCRIPT)
ADB_EXE = str(paths.ADB_EXE)
SPEEDTEST_FILE = str(paths.SPEEDTEST_FILE)

logger = setup_logging()
snapshots = SnapshotManager()

app = Flask(
    __name__,
    template_folder=str(paths.TEMPLATES_DIR),
    static_folder=str(paths.STATIC_DIR),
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
            return redirect(url_for("overview.index"))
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
            resp = make_response(redirect(url_for("overview.index")))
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



# ---------------- MODULE 1 HELPERS: DEVICES ----------------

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


def _parse_bridge_fdb(ports_lines, macs_lines):
    """Parse OpenWrt br-lan port_no mapping and brctl showmacs FDB into {mac: iface_name}."""
    port_map = {}
    for line in ports_lines:
        if ":" not in line:
            continue
        iface, raw_no = line.split(":", 1)
        iface = iface.strip()
        raw_no = raw_no.strip()
        if not iface or not raw_no:
            continue
        try:
            port_map[int(raw_no, 0)] = iface
        except ValueError:
            continue
    mac_iface = {}
    for line in macs_lines:
        cols = line.split()
        if len(cols) >= 3 and cols[0].isdigit() and cols[2].lower() == "no":
            pno = int(cols[0])
            mac = cols[1].lower()
            if pno in port_map:
                mac_iface[mac] = port_map[pno]
    return port_map, mac_iface


def _fetch_devices_raw():
    cmd = (
        "echo '===LEASES==='; cat /tmp/dhcp.leases 2>/dev/null; "
        "echo '===NEIGH==='; ip -4 neigh show dev br-lan 2>/dev/null; "
        "echo '===DHCP==='; uci show dhcp 2>/dev/null; "
        "echo '===W24==='; iwinfo phy0-ap0 assoclist 2>/dev/null; "
        "echo '===W5==='; iwinfo phy1-ap0 assoclist 2>/dev/null; "
        "echo '===BRPORTS==='; for p in /sys/class/net/br-lan/brif/*; do echo \"$(basename $p):$(cat $p/port_no 2>/dev/null)\"; done; "
        "echo '===BRMACS==='; brctl showmacs br-lan 2>/dev/null"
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
    br_ports, br_mac_iface = _parse_bridge_fdb(parts.get("BRPORTS", []), parts.get("BRMACS", []))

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
        if wf:
            online = True
            band = wf["band"]
            signal = wf["signal"]
            snr = wf["snr"]
        elif br_ports:
            iface = br_mac_iface.get(mac, "")
            if iface == "phy0-ap0":
                online = True
                band = "2.4 ГГц"
            elif iface == "phy1-ap0":
                online = True
                band = "5 ГГц"
            elif iface:
                online = True
                band = "LAN / Кабель"
            else:
                online = False
                band = "Офлайн"
            signal = None
            snr = None
        else:
            online = nb_state in ("REACHABLE", "DELAY", "PROBE", "PERMANENT")
            band = "LAN / Кабель" if online else "Офлайн"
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
    snapshots.invalidate("devices")


def _fetch_devices_with_meta():
    def _load():
        devices = _fetch_devices_raw()
        monitor.record_device_observation(devices)
        return devices

    return snapshots.get("devices", _load)


def _fetch_devices_cached():
    devices, _ = _fetch_devices_with_meta()
    return [dict(d) for d in devices]



# ---------------- MODULE 2 HELPERS: ROUTER STATS ----------------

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


_stats_lifecycle_lock = threading.Lock()
_stats_stop_event = threading.Event()
_stats_thread = None


def _start_stats_collector(interval: float = 5.0):
    global _stats_thread_started, _stats_stop_event, _stats_thread
    with _stats_lifecycle_lock:
        if _stats_thread_started and _stats_thread is not None and _stats_thread.is_alive():
            return
        _stats_thread_started = True
        stop_evt = threading.Event()
        _stats_stop_event = stop_evt

        def _loop():
            while not stop_evt.is_set():
                try:
                    _collect_router_stats_sample()
                except Exception as e:
                    logger.warning("Stats collector poll failed: %s", type(e).__name__)
                if stop_evt.wait(interval):
                    break

        t = threading.Thread(target=_loop, name="RouterStatsCollector", daemon=True)
        t.start()
        _stats_thread = t


def stop_stats_collector(timeout: float = 5.0) -> bool:
    global _stats_thread_started, _stats_thread
    with _stats_lifecycle_lock:
        _stats_stop_event.set()
        t = _stats_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    stopped = (t is None or not t.is_alive())
    with _stats_lifecycle_lock:
        if stopped:
            _stats_thread = None
            _stats_thread_started = False
    return stopped



# ---------------- REGISTER BLUEPRINTS ----------------

sys.modules.setdefault("app", sys.modules[__name__])
from routes import register_blueprints  # noqa: E402

register_blueprints(app)


# ---------------- BACKGROUND SERVICES & ENTRYPOINT ----------------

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
    try:
        from services import scenarios as scenarios_svc
        scenarios_svc.recover_interrupted_runs()
    except Exception:
        logger.warning("Failed to recover interrupted scenario runs", exc_info=True)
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

