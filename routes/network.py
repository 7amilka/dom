"""Podkop VPN, adblock-fast, Intercept-DNS, router logs, Wi-Fi reload, and reboot routes."""

import re
import shlex
import threading
import time
from flask import Blueprint, jsonify, request

import app as app_mod

bp = Blueprint("network", __name__)


@bp.route("/api/podkop/status")
def api_podkop_status():
    cmd = (
        "echo '===PID==='; pgrep sing-box 2>/dev/null; "
        "echo '===TYPE==='; uci -q get podkop.main.connection_type; "
        "echo '===COMM==='; uci -q get podkop.main.community_lists; "
        "echo '===DOMAINS==='; uci -q get podkop.main.user_domains"
    )
    out, _, _ = app_mod.router.exec_cmd(cmd, timeout=8)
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


@bp.route("/api/podkop/check", methods=["POST"])
def api_podkop_check():
    domain = ((request.get_json(silent=True) or {}).get("domain") or "").strip().lower()
    if not app_mod.DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректное доменное имя"}), 400

    out, _, _ = app_mod.router.exec_cmd(f"nslookup {shlex.quote(domain)} 127.0.0.1 2>&1", timeout=8)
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


@bp.route("/api/podkop/domains", methods=["POST"])
def api_podkop_domains():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    domain = (body.get("domain") or "").strip().lower()
    if action not in ("add", "remove") or not app_mod.DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректные параметры"}), 400

    op = "add_list" if action == "add" else "del_list"
    arg = shlex.quote(f"podkop.main.user_domains={domain}")
    cmd = f"uci {op} {arg} && uci commit podkop && /etc/init.d/podkop reload 2>&1"
    out, err, code = app_mod.router.exec_cmd(cmd, timeout=20, slow=True, retry_policy="write")
    return jsonify({"ok": code == 0, "domain": domain, "action": action, "output": (out + err).strip()})


# ---------------- MODULE 4: ADBLOCK-FAST & INTERCEPT-DNS ----------------

def _auto_resume_adblock():
    # uses app_mod adblock state, app_mod._adblock_pause_timer
    try:
        app_mod.router.exec_cmd("/etc/init.d/adblock-fast start 2>&1", timeout=25, slow=True, retry_policy="write")
    except Exception:
        app_mod.logger.exception("Auto-resume adblock-fast failed")
    with app_mod._state_lock:
        app_mod._adblock_paused_until = 0
        app_mod._adblock_pause_timer = None


@bp.route("/api/adblock/status")
def api_adblock_status():
    cmd = (
        "echo '===STAT==='; /etc/init.d/adblock-fast status 2>&1; "
        "echo '===EN==='; uci -q get adblock-fast.config.enabled; "
        "echo '===ALLOW==='; uci -q get adblock-fast.config.allowed_domain; "
        "echo '===BLOCK==='; uci -q get adblock-fast.config.blocked_domain; "
        "echo '===INT_EN==='; uci -q get firewall.intercept_dns.enabled; "
        "echo '===NFT==='; nft list chain inet fw4 dstnat_lan 2>&1"
    )
    out, _, _ = app_mod.router.exec_cmd(cmd, timeout=10)
    sec = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("===") and line.endswith("==="):
            cur = line.strip("=")
            sec[cur] = []
        elif cur:
            sec[cur].append(line)

    stat_text = app_mod.strip_ansi("\n".join(sec.get("STAT", [])))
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

    with app_mod._state_lock:
        paused_remaining = max(0, int(app_mod._adblock_paused_until - time.time()))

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


@bp.route("/api/adblock/pause", methods=["POST"])
def api_adblock_pause():
    # uses app_mod adblock state
    try:
        minutes = int((request.get_json(silent=True) or {}).get("minutes", 15))
    except (TypeError, ValueError):
        minutes = 15
    minutes = max(1, min(60, minutes))
    out, err, code = app_mod.router.exec_cmd("/etc/init.d/adblock-fast stop 2>&1", timeout=20, slow=True, retry_policy="write")
    with app_mod._state_lock:
        if app_mod._adblock_pause_timer:
            app_mod._adblock_pause_timer.cancel()
        app_mod._adblock_paused_until = time.time() + minutes * 60
        app_mod._adblock_pause_timer = threading.Timer(minutes * 60, _auto_resume_adblock)
        app_mod._adblock_pause_timer.daemon = True
        app_mod._adblock_pause_timer.start()
    return jsonify({"ok": code == 0, "paused_minutes": minutes, "output": app_mod.strip_ansi(out + err).strip()})


@bp.route("/api/adblock/resume", methods=["POST"])
def api_adblock_resume():
    # uses app_mod adblock state
    with app_mod._state_lock:
        if app_mod._adblock_pause_timer:
            app_mod._adblock_pause_timer.cancel()
            app_mod._adblock_pause_timer = None
        app_mod._adblock_paused_until = 0
    out, err, code = app_mod.router.exec_cmd("/etc/init.d/adblock-fast start 2>&1", timeout=25, slow=True, retry_policy="write")
    return jsonify({"ok": code == 0, "output": app_mod.strip_ansi(out + err).strip()})


@bp.route("/api/adblock/intercept", methods=["POST"])
def api_adblock_intercept():
    enabled = bool((request.get_json(silent=True) or {}).get("enabled", True))
    val = "1" if enabled else "0"
    arg = shlex.quote(f"firewall.intercept_dns.enabled={val}")
    cmd = f"uci set {arg} && uci commit firewall && /etc/init.d/firewall reload 2>&1"
    out, err, code = app_mod.router.exec_cmd(cmd, timeout=15, slow=True, retry_policy="write")
    return jsonify({"ok": code == 0, "enabled": enabled, "output": (out + err).strip()})


@bp.route("/api/adblock/list", methods=["POST"])
def api_adblock_list():
    body = request.get_json(silent=True) or {}
    list_type = body.get("list_type")
    action = body.get("action")
    domain = (body.get("domain") or "").strip().lower()
    if list_type not in ("allowed", "blocked") or action not in ("add", "remove") or not app_mod.DOMAIN_RE.match(domain):
        return jsonify({"error": "Некорректные параметры"}), 400
    opt = "allowed_domain" if list_type == "allowed" else "blocked_domain"
    op = "add_list" if action == "add" else "del_list"
    arg = shlex.quote(f"adblock-fast.config.{opt}={domain}")
    cmd = f"uci {op} {arg} && uci commit adblock-fast && /etc/init.d/adblock-fast reload 2>&1"
    out, err, code = app_mod.router.exec_cmd(cmd, timeout=25, slow=True, retry_policy="write")
    return jsonify({"ok": code == 0, "output": app_mod.strip_ansi(out + err).strip()})


# ---------------- MODULE 5: SERVICE TILES ----------------


@bp.route("/api/logs")
def api_logs():
    flt = (request.args.get("filter") or "all").strip().lower()
    out, _, _ = app_mod.router.exec_cmd("logread -l 120 2>/dev/null", timeout=8)
    lines = out.splitlines()
    if flt == "dnsmasq":
        lines = [l for l in lines if "dnsmasq" in l.lower()]
    elif flt == "podkop":
        lines = [l for l in lines if any(k in l.lower() for k in ("podkop", "sing-box"))]
    elif flt == "wifi":
        lines = [l for l in lines if any(k in l.lower() for k in ("hostapd", "wifi", "wlan", "phy0", "phy1", "mt79"))]
    return jsonify({"filter": flt, "lines": lines[-100:]})


@bp.route("/api/router/wifi-reload", methods=["POST"])
def api_router_wifi_reload():
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify({"error": "Требуется подтверждение"}), 400
    out, err, code = app_mod.router.exec_cmd("wifi reload 2>&1", timeout=15, slow=True, retry_policy="write")
    return jsonify({"ok": code == 0, "output": (out + err).strip() or "Wi-Fi перезагружается"})


@bp.route("/api/router/reboot", methods=["POST"])
def api_router_reboot():
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify({"error": "Требуется подтверждение"}), 400
    try:
        app_mod.router.exec_cmd("reboot >/dev/null 2>&1 &", timeout=5, slow=True, retry_policy="write")
    except Exception:
        pass
    return jsonify({"ok": True, "message": "Команда перезагрузки отправлена на роутер AX3000T"})


# ---------------- UPGRADE 4: INTERACTIVE LAN TOPOLOGY ----------------
