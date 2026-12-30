"""Overview, health, router stats, services, events, quality reports, and notifications routes."""

import concurrent.futures
import time
from flask import Blueprint, jsonify, render_template, request

import app as app_mod

bp = Blueprint("overview", __name__)


@bp.route("/")
def index():
    token = request.cookies.get(app_mod.auth.SESSION_COOKIE)
    csrf_token = app_mod.auth.get_csrf_token_for_session(token)
    return render_template("index.html", csrf_token=csrf_token)


@bp.route("/api/health")
def api_health():
    h = app_mod.monitor.get_monitor_health()
    with app_mod._state_lock:
        h["stats_samples"] = len(app_mod._stats_buffer)
    h["ssh"] = app_mod.router.get_metrics()
    h["snapshots"] = app_mod.snapshots.stats()
    return jsonify(h)




@bp.route("/api/router/stats")
def api_router_stats():
    def _load_stats():
        with app_mod._state_lock:
            latest = app_mod._stats_buffer[-1] if app_mod._stats_buffer else None
        if latest is None or (time.time() - latest.get("ts", 0)) > 15:
            latest = app_mod._collect_router_stats_sample()
        return dict(latest)

    latest, meta = app_mod.snapshots.get("router_stats", _load_stats)
    with app_mod._state_lock:
        history = list(app_mod._stats_buffer)[-24:]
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
    resp["health"] = app_mod.monitor.get_monitor_health()
    resp["snapshot_age_seconds"] = meta["snapshot_age_seconds"]
    resp["sample_age_seconds"] = meta.get("sample_age_seconds", meta["snapshot_age_seconds"])
    resp["cache_age_seconds"] = meta.get("cache_age_seconds", 0.0)
    resp["stale"] = meta["stale"]
    return jsonify(resp)


# ---------------- MODULE 3: PODKOP (VPN) ----------------


@bp.route("/api/services")
def api_services():
    dcfg = app_mod.load_devices_config()
    router_ip = dcfg["router"]["ip"]
    j_ips = dcfg["jarvis"]["ips"]
    j_port = dcfg["jarvis"].get("http_port", 8080)
    printer_ip = dcfg["printer"]["ip"]
    obmen = dcfg["obmen"]
    lg_ip = (dcfg["lg"]["ips"] or [""])[0]
    sam_ip = (dcfg["samsung"]["ips"] or [""])[0]

    def check_all():
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            f_router = ex.submit(app_mod.tcp_check, router_ip, 80, 1.2) if router_ip else None
            f_j0 = ex.submit(app_mod.tcp_check, j_ips[0], j_port, 1.2) if len(j_ips) > 0 else None
            f_j1 = ex.submit(app_mod.tcp_check, j_ips[1], j_port, 1.2) if len(j_ips) > 1 else None
            f_printer = ex.submit(app_mod.tcp_check, printer_ip, 80, 1.2) if printer_ip else None
            f_smb = ex.submit(app_mod.tcp_check, obmen["host"], obmen["port"], 0.8)
            f_lg_tcp = ex.submit(app_mod.tcp_check, lg_ip, 3000, 1.0) if lg_ip else None
            f_lg_ping = ex.submit(app_mod.ping_once_ms, lg_ip, 900) if lg_ip else None
            f_sam_tcp = ex.submit(app_mod.tcp_check, sam_ip, 8001, 1.0) if sam_ip else None
            f_sam_ping = ex.submit(app_mod.ping_once_ms, sam_ip, 900) if sam_ip else None

            j0 = f_j0.result() if f_j0 else False
            j1 = f_j1.result() if f_j1 else False
            jarvis_online = j0 or j1
            jarvis_url = f"http://{dcfg['jarvis']['domain']}:{j_port}/" if j0 else (f"http://{j_ips[1]}:{j_port}/" if j1 else f"http://{dcfg['jarvis']['domain']}:{j_port}/")
            jarvis_note = f"{dcfg['jarvis']['domain']} ({j_ips[0]})" if j0 else (f"Временный IP {j_ips[1]}" if j1 else "Офлайн")

            lg_online = (f_lg_tcp.result() if f_lg_tcp else False) or ((f_lg_ping.result() is not None) if f_lg_ping else False)
            sam_online = (f_sam_tcp.result() if f_sam_tcp else False) or ((f_sam_ping.result() is not None) if f_sam_ping else False)

            return [
                {
                    "id": "router",
                    "name": "Роутер LuCI",
                    "subtitle": f"{dcfg['router']['name']} · {dcfg['router']['domain']}",
                    "url": f"http://{router_ip}/",
                    "online": f_router.result() if f_router else False,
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
                    "online": f_printer.result() if f_printer else False,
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

    services_list, meta = app_mod.snapshots.get("services", check_all)
    return jsonify({"services": services_list, "snapshot_age_seconds": meta["snapshot_age_seconds"], "stale": meta["stale"]})


# ---------------- MODULE 6: DEVICE CONTROLS ----------------


@bp.route("/api/notifications/config", methods=["GET", "POST"])
def api_notifications_config():
    if request.method == "GET":
        return jsonify(app_mod.monitor.get_notif_config_masked())
    body = request.get_json(silent=True) or {}
    cfg = app_mod.monitor.update_notif_config(body)
    return jsonify({"ok": True, "config": cfg})


@bp.route("/api/notifications/test", methods=["POST"])
def api_notifications_test():
    ok, msg = app_mod.monitor.send_telegram(
        "✅ <b>Тест уведомлений Домашней сети</b>\nПанель AX3000T успешно подключена к Telegram!",
        category="test",
        force=True,
    )
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@bp.route("/api/notifications/log")
def api_notifications_log():
    return jsonify(app_mod.monitor.get_notif_log())




@bp.route("/api/events")
def api_events():
    category = (request.args.get("category") or "").strip() or None
    mac = (request.args.get("mac") or "").strip() or None
    try:
        limit = int(request.args.get("limit", 100))
    except ValueError:
        limit = 100
    events = app_mod.monitor.get_system_events(category=category, mac=mac, limit=limit)
    return jsonify({"events": events, "count": len(events)})


@bp.route("/api/reports/network")
def api_reports_network():
    report = app_mod.monitor.get_network_quality_report()
    report["health"] = app_mod.monitor.get_monitor_health()
    return jsonify(report)


@bp.route("/api/reports/network/series")
def api_reports_network_series():
    range_key = (request.args.get("range") or "24h").strip().lower()
    data = app_mod.monitor.get_network_quality_series(range_key=range_key)
    return jsonify(data)


@bp.route("/api/home/summary")
def api_home_summary():
    from services import home_health
    return jsonify(home_health.build_home_summary(app_mod.snapshots, app_mod.monitor))
