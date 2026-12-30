"""Diagnostics, device controls, WoL, Jarvis ADB reboot, ping/speedtest, and layered internet diagnosis."""

import concurrent.futures
import datetime
import ipaddress
import json
import os
import socket
import time

import requests
from flask import Blueprint, jsonify, request

import app as app_mod

bp = Blueprint("diagnostics", __name__)


def _get_print_queue_count():
    try:
        res = app_mod.subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Printer | Where-Object {$_.Name -like '*Pantum*'} | ForEach-Object { Get-PrintJob -PrinterName $_.Name -ErrorAction SilentlyContinue } | Measure-Object).Count"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        txt = (res.stdout or "").strip()
        return int(txt) if txt.isdigit() else 0
    except Exception:
        return 0


@bp.route("/api/actions/status")
def api_actions_status():
    dcfg = app_mod.load_devices_config()
    pc_ip = dcfg["pc"]["ip"]
    pc_mac = dcfg["pc"]["mac"]
    j_ips = dcfg["jarvis"]["ips"]
    j_http = dcfg["jarvis"].get("http_port", 8080)
    j_adb = dcfg["jarvis"].get("adb_port", 5555)
    printer_ip = dcfg["printer"]["ip"]
    lg_ip = dcfg["lg"]["ips"][0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        f_pc = ex.submit(app_mod.ping_once_ms, pc_ip, 1000)
        f_j0 = ex.submit(app_mod.tcp_check, j_ips[0], j_http, 1.0)
        f_j1 = ex.submit(app_mod.tcp_check, j_ips[1], j_http, 1.0) if len(j_ips) > 1 else None
        f_j0_adb = ex.submit(app_mod.tcp_check, j_ips[0], j_adb, 1.0)
        f_j1_adb = ex.submit(app_mod.tcp_check, j_ips[1], j_adb, 1.0) if len(j_ips) > 1 else None
        f_p9100 = ex.submit(app_mod.tcp_check, printer_ip, 9100, 1.0)
        f_p80 = ex.submit(app_mod.tcp_check, printer_ip, 80, 1.0)
        f_pq = ex.submit(_get_print_queue_count)
        f_lg = ex.submit(app_mod.ping_once_ms, lg_ip, 1000)

        j0_ok = f_j0.result() or f_j0_adb.result()
        j1_ok = (f_j1.result() if f_j1 else False) or (f_j1_adb.result() if f_j1_adb else False)
        jarvis_ip = j_ips[0] if j0_ok else (j_ips[1] if j1_ok and len(j_ips) > 1 else None)
        return jsonify({
            "pc": {"online": f_pc.result() is not None, "ping_ms": f_pc.result(), "mac": pc_mac, "ip": pc_ip},
            "jarvis": {
                "online": jarvis_ip is not None,
                "ip": jarvis_ip,
                "adb_ready": f_j0_adb.result() or (f_j1_adb.result() if f_j1_adb else False),
                "adb_installed": app_mod.os.path.exists(app_mod.ADB_EXE),
            },
            "printer": {
                "online": f_p9100.result() or f_p80.result(),
                "port_9100": f_p9100.result(),
                "ews_80": f_p80.result(),
                "queue_count": f_pq.result(),
            },
            "lgtv": {"online": f_lg.result() is not None, "ping_ms": f_lg.result(), "ip": lg_ip},
        })


@bp.route("/api/actions/wol", methods=["POST"])
def api_actions_wol():
    dcfg = app_mod.load_devices_config()
    mac = ((request.get_json(silent=True) or {}).get("mac") or dcfg["pc"]["mac"]).strip()
    if not app_mod.MAC_RE.match(mac):
        return jsonify({"error": "Некорректный MAC-адрес"}), 400
    app_mod.tv_control.send_wol(mac)
    return jsonify({"ok": True, "message": f"Магический пакет WoL отправлен на {mac}"})


@bp.route("/api/actions/jarvis/reboot", methods=["POST"])
def api_actions_jarvis_reboot():
    if not app_mod.os.path.exists(app_mod.ADB_EXE):
        return jsonify({"ok": False, "error": "adb.exe не найден"}), 500
    dcfg = app_mod.load_devices_config()
    j_cfg = dcfg.get("jarvis") or {}
    j_ips = [ip for ip in (j_cfg.get("ips") or []) if ip]
    j_adb = j_cfg.get("adb_port", 5555)
    if not j_ips:
        return jsonify({"ok": False, "error": "IP колонки Джарвис не настроен в devices.json"}), 400
    target_ip = next((ip for ip in j_ips if app_mod.tcp_check(ip, j_adb, 1.0)), None)
    if not target_ip:
        return jsonify({"ok": False, "error": f"Колонка Джарвис недоступна по ADB (порт {j_adb})"}), 400
    addr = f"{target_ip}:{j_adb}"
    cflags = app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        r1 = app_mod.subprocess.run([app_mod.ADB_EXE, "connect", addr], capture_output=True, text=True, timeout=6, creationflags=cflags)
        c_out = ((r1.stdout or "") + " " + (r1.stderr or "")).strip()
        if r1.returncode != 0 or any(k in c_out.lower() for k in ("unable to connect", "cannot connect", "failed to connect")):
            return jsonify({"ok": False, "target": addr, "error": "Не удалось подключиться по ADB", "output": c_out}), 502
        r2 = app_mod.subprocess.run([app_mod.ADB_EXE, "-s", addr, "reboot"], capture_output=True, text=True, timeout=6, creationflags=cflags)
        return jsonify({"ok": r2.returncode == 0, "target": addr, "output": ((r1.stdout or "") + "\n" + (r2.stdout or "") + (r2.stderr or "")).strip()})
    except app_mod.subprocess.TimeoutExpired:
        return jsonify({"ok": False, "target": addr, "error": "Таймаут выполнения команды ADB"}), 504


# ---------------- MODULE 7: PING MONITOR & SPEEDTEST ----------------

@bp.route("/api/net/ping")
def api_net_ping():
    dcfg = app_mod.load_devices_config()
    targets = [
        ("router", "Роутер", dcfg["router"]["ip"]),
        ("isp", dcfg["isp_gateway"]["label"], dcfg["isp_gateway"]["ip"]),
        ("ya", "ya.ru", "ya.ru"),
        ("cf", "1.1.1.1", "1.1.1.1"),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {k: ex.submit(app_mod.ping_once_ms, host, 1500) for k, _, host in targets}
        results = {}
        for k, label, host in targets:
            results[k] = {"label": label, "host": host, "ms": futs[k].result()}
    return jsonify({"timestamp": datetime.datetime.now().strftime("%H:%M:%S"), "results": results})


def _load_speedtest_history():
    if not app_mod.os.path.exists(app_mod.SPEEDTEST_FILE):
        return []
    try:
        with open(app_mod.SPEEDTEST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


@bp.route("/api/net/speedtest/history")
def api_speedtest_history():
    return jsonify({"history": _load_speedtest_history()})


@bp.route("/api/net/speedtest", methods=["POST"])
def api_speedtest_run():
    if not app_mod._speedtest_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "Замер скорости уже выполняется, дождитесь завершения"}), 409
    try:
        ping_ms = app_mod.ping_once_ms("1.1.1.1", 1500)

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
        app_mod.write_json_atomic(app_mod.SPEEDTEST_FILE, history)
        return jsonify({"ok": True, "result": entry, "history": history})
    except requests.RequestException as e:
        app_mod.logger.warning("Speedtest network error: %s", type(e).__name__)
        return jsonify({"ok": False, "error": f"Ошибка сети при замере скорости ({type(e).__name__})"}), 502
    finally:
        app_mod._speedtest_lock.release()


# ---------------- MODULE 8: STATIC DHCP & .LAN ----------------


@bp.route("/api/diag/ping", methods=["POST"])
def api_diag_ping():
    target = ((request.get_json(silent=True) or {}).get("target") or "").strip()
    if not app_mod.HOST_RE.match(target):
        return jsonify({"error": "Некорректный адрес"}), 400
    res = app_mod.subprocess.run(
        ["ping", "-n", "4", "-w", "1500", target],
        capture_output=True,
        timeout=12,
        creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    out = app_mod._decode_win(res.stdout or res.stderr or b"").strip()
    return jsonify({"ok": res.returncode == 0, "output": out})


@bp.route("/api/diag/nslookup", methods=["POST"])
def api_diag_nslookup():
    body = request.get_json(silent=True) or {}
    domain = (body.get("domain") or "").strip()
    router_ip = (app_mod.load_devices_config().get("router", {}).get("ip") or "").strip()
    dns = (body.get("dns") or "router").strip()
    if dns == "router":
        dns = router_ip
    if not app_mod.HOST_RE.match(domain):
        return jsonify({"error": "Некорректный домен"}), 400
    allowed_dns = {"8.8.8.8", "1.1.1.1", "router.lan"}
    if router_ip:
        allowed_dns.add(router_ip)
    is_private_gw = bool(app_mod.IPV4_RE.match(dns) and dns.endswith(".1") and ipaddress.IPv4Address(dns).is_private)
    if dns not in allowed_dns and not is_private_gw:
        return jsonify({"error": "Недопустимый DNS-сервер"}), 400
    res = app_mod.subprocess.run(
        ["nslookup", domain, dns],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return jsonify({"ok": True, "domain": domain, "dns": dns, "output": (res.stdout + "\n" + res.stderr).strip()})



@bp.route("/api/diag/internet")
def api_diag_internet():
    """Structured layered internet diagnosis: LAN -> Router -> WAN -> DNS -> Podkop."""
    probe = (request.args.get("probe") or "").strip().lower() in ("1", "true", "yes")
    dcfg = app_mod.load_devices_config()
    router_ip = (dcfg.get("router", {}).get("ip") or "").strip() or "router.lan"
    health = app_mod.monitor.get_monitor_health()
    subs = health.get("subsystems") or {}
    ssh_fast = (app_mod.router.get_metrics() or {}).get("fast") or {}

    layers = {
        "lan": {"status": "ok", "detail": "Локальная панель отвечает"},
        "router": {"status": "unknown", "detail": "Нет свежих данных о роутере"},
        "wan": {"status": "unknown", "detail": "Нет свежих данных о WAN"},
        "dns": {"status": "unknown", "detail": "Проверка DNS не запускалась"},
        "podkop": {"status": "unknown", "detail": "Нет свежих данных о Podkop"},
    }

    if probe:
        # Active lightweight probes when explicitly requested
        r_ms = app_mod.ping_once_ms(router_ip, 900)
        layers["router"] = (
            {"status": "ok", "detail": f"Роутер отвечает ({r_ms} мс)"}
            if r_ms is not None
            else {"status": "down", "detail": "Роутер не отвечает на ping"}
        )
        w1 = app_mod.ping_once_ms("1.1.1.1", 1000)
        w2 = app_mod.ping_once_ms("8.8.8.8", 1000) if w1 is None else None
        w_ms = w1 if w1 is not None else w2
        layers["wan"] = (
            {"status": "ok", "detail": f"Внешний канал доступен ({w_ms} мс)"}
            if w_ms is not None
            else {"status": "down", "detail": "1.1.1.1 и 8.8.8.8 не отвечают"}
        )
        try:
            socket.getaddrinfo("ya.ru", 443)
            layers["dns"] = {"status": "ok", "detail": "DNS-резолвинг работает"}
        except Exception:
            layers["dns"] = {"status": "down", "detail": "Ошибка разрешения DNS"}
        pk = app_mod._is_podkop_running()
        if pk == "running":
            layers["podkop"] = {"status": "ok", "detail": "Podkop (sing-box) запущен"}
        elif pk == "stopped":
            layers["podkop"] = {"status": "degraded", "detail": "Podkop (sing-box) остановлен"}
        else:
            layers["podkop"] = {"status": "unknown", "detail": "Не удалось проверить Podkop по SSH"}
    else:
        # Reuse cached monitor/SSH state by default (zero extra load on router)
        if ssh_fast.get("last") is not None:
            if ssh_fast["last"].get("ok"):
                layers["router"] = {"status": "ok", "detail": f"SSH-опрос успешен ({ssh_fast['last'].get('total_ms')} мс)"}
            else:
                layers["router"] = {"status": "down", "detail": "Последний SSH-опрос роутера завершился ошибкой"}
        elif subs.get("devices", {}).get("ok") is True:
            layers["router"] = {"status": "ok", "detail": "Роутер отвечает на фоновый опрос"}
        elif subs.get("devices", {}).get("ok") is False:
            layers["router"] = {"status": "down", "detail": subs["devices"].get("error") or "Ошибка опроса роутера"}

        if app_mod.monitor._wan_is_down:
            layers["wan"] = {"status": "down", "detail": "Монитор зафиксировал потерю WAN"}
        elif subs.get("wan", {}).get("ok") is True:
            layers["wan"] = {"status": "ok", "detail": "Внешний канал доступен по данным монитора"}

        if layers["wan"]["status"] == "ok":
            layers["dns"] = {"status": "ok", "detail": "Сбоев DNS не зафиксировано (запустите с ?probe=1 для прямой проверки)"}

        pk_cached = app_mod.monitor._last_podkop_state
        if pk_cached == "running":
            layers["podkop"] = {"status": "ok", "detail": "Podkop (sing-box) работает"}
        elif pk_cached == "stopped":
            layers["podkop"] = {"status": "degraded", "detail": "Podkop (sing-box) остановлен"}

    if layers["router"]["status"] == "down":
        cause = "Нет связи с роутером AX3000T — проверьте питание роутера или локальное подключение."
    elif layers["wan"]["status"] == "down":
        cause = "Роутер доступен, но нет выхода в интернет (WAN) — вероятный сбой на стороне провайдера."
    elif layers["dns"]["status"] == "down":
        cause = "Интернет по IP работает, но не работает DNS — проверьте adblock-fast или dnsmasq на роутере."
    elif layers["podkop"]["status"] == "degraded":
        cause = "Базовый интернет работает, но VPN-сервис Podkop (sing-box) остановлен."
    elif all(v["status"] in ("ok", "unknown") for v in layers.values()):
        cause = "Сбоев на проверенных уровнях сети не обнаружено."
    else:
        cause = "Частичная деградация сети — проверьте детали по уровням."

    return jsonify({
        "probed": probe,
        "layers": layers,
        "probable_cause": cause,
    })
