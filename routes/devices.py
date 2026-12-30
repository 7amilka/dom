"""Devices list, metadata/rooms, presence history, topology, and static DHCP routes."""

import ipaddress
import re
import shlex
from flask import Blueprint, jsonify, request

import app as app_mod

bp = Blueprint("devices", __name__)


@bp.route("/api/devices")
def api_devices():
    devices, meta = app_mod._fetch_devices_with_meta()
    return jsonify({
        "devices": devices,
        "total": len(devices),
        "online_count": sum(1 for d in devices if d["online"]),
        "unknown_count": sum(1 for d in devices if d["unknown"]),
        "snapshot_age_seconds": meta["snapshot_age_seconds"],
        "stale": meta["stale"],
    })


@bp.route("/api/devices/meta", methods=["POST"])
def api_devices_meta():
    body = request.get_json(silent=True) or {}
    mac = (body.get("mac") or "").strip().lower().replace("-", ":")
    if not app_mod.MAC_RE.match(mac):
        return jsonify({"ok": False, "error": "Некорректный MAC-адрес"}), 400
    known = body.get("known") if "known" in body else None
    note = body.get("note") if "note" in body else None
    icon = body.get("icon") if "icon" in body else None
    room = body.get("room") if "room" in body else None
    pinned = body.get("pinned") if "pinned" in body else None
    pos_x = None
    pos_y = None
    try:
        if "pos_x" in body and body["pos_x"] is not None:
            pos_x = float(body["pos_x"])
        if "pos_y" in body and body["pos_y"] is not None:
            pos_y = float(body["pos_y"])
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Некорректные координаты"}), 400
    updated = app_mod.monitor.update_device_meta(
        mac,
        known=known,
        note=note,
        icon=icon,
        room=room,
        pos_x=pos_x,
        pos_y=pos_y,
        pinned=pinned,
    )
    app_mod._invalidate_devices_cache()
    return jsonify({"ok": True, "meta": updated})


@bp.route("/api/devices/history")
def api_devices_history():
    return jsonify(app_mod.monitor.get_presence_history(limit=100))


@bp.route("/api/topology")
def api_topology():
    dcfg = app_mod.load_devices_config()
    r_ip = dcfg["router"]["ip"]
    r_name = dcfg["router"]["name"]
    devices = app_mod._fetch_devices_cached()

    nodes = [
        {"id": "internet", "label": "Интернет\n(WAN)", "group": "internet", "level": 0, "title": "Внешняя сеть (WAN)"},
        {"id": "router", "label": f"{r_name}\n{r_ip}", "group": "router", "level": 1, "title": f"Роутер OpenWrt {r_name} ({dcfg['router']['domain']})"},
        {"id": "band_5g", "label": "Wi-Fi 5 ГГц\nhome144", "group": "band", "level": 2, "title": "Беспроводная сеть 5 ГГц (phy1-ap0)"},
        {"id": "band_24g", "label": "Wi-Fi 2.4 ГГц\nhome144", "group": "band", "level": 2, "title": "Беспроводная сеть 2.4 ГГц (phy0-ap0)"},
        {"id": "band_lan", "label": "LAN / Кабель", "group": "band", "level": 2, "title": "Проводные устройства (br-lan)"},
    ]
    edges = [
        {"id": "e_inet_router", "from": "internet", "to": "router"},
        {"id": "e_router_5g", "from": "router", "to": "band_5g"},
        {"id": "e_router_24g", "from": "router", "to": "band_24g"},
        {"id": "e_router_lan", "from": "router", "to": "band_lan"},
    ]

    has_offline_unknown_band = False
    for d in devices:
        nid = "dev_" + d["mac"].replace(":", "")
        eff_band = d["band"] if d["band"] in ("5 ГГц", "2.4 ГГц", "LAN / Кабель") else (d.get("last_band") or "")
        if eff_band == "5 ГГц":
            parent = "band_5g"
        elif eff_band == "2.4 ГГц":
            parent = "band_24g"
        elif eff_band == "LAN / Кабель":
            parent = "band_lan"
        else:
            parent = "band_offline"
            has_offline_unknown_band = True

        grp = "unknown" if d["unknown"] else ("online" if d["online"] else "offline")
        sig = f" ({d['signal']} dBm)" if d.get("signal") is not None else ""
        icon_prefix = f"{d['icon']} " if d.get("icon") else ""
        room_suffix = f"\n[{d['room']}]" if d.get("room") else ""
        label = f"{icon_prefix}{d['name']}\n{d['ip'] or d['mac']}{room_suffix}"
        tooltip = (
            f"Имя: {d['name']}\n"
            f".lan: {d['lan_domain'] or '—'}\n"
            f"IP: {d['ip'] or '—'}\n"
            f"MAC: {d['mac']}\n"
            f"Комната: {d.get('room') or '—'}\n"
            f"Производитель: {d.get('vendor', '—')}\n"
            f"Канал: {d['band']}{sig}\n"
            f"Заметка: {d.get('note') or '—'}\n"
            f"Статус: {'Новое / неизвестное' if d['unknown'] else ('Онлайн' if d['online'] else 'Офлайн')}"
        )
        node = {
            "id": nid,
            "label": label,
            "group": grp,
            "level": 3,
            "title": tooltip,
            "room": d.get("room") or "",
            "pinned": bool(d.get("pinned")),
            "meta": d,
        }
        if d.get("pos_x") is not None and d.get("pos_y") is not None:
            node["x"] = d["pos_x"]
            node["y"] = d["pos_y"]
        nodes.append(node)
        edges.append({"id": f"e_{parent}_{nid}", "from": parent, "to": nid, "dashes": not d["online"]})

    if has_offline_unknown_band:
        nodes.insert(5, {"id": "band_offline", "label": "Офлайн / Нет связи", "group": "band", "level": 2, "title": "Устройства не в сети (канал не определён)"})
        edges.insert(4, {"id": "e_router_offline", "from": "router", "to": "band_offline", "dashes": True})

    return jsonify({"nodes": nodes, "edges": edges})


@bp.route("/api/dhcp/static", methods=["GET", "POST"])
def api_dhcp_static():
    if request.method == "GET":
        out, _, _ = app_mod.router.exec_cmd("uci show dhcp 2>/dev/null", timeout=8)
        hosts = app_mod._parse_uci_dhcp_hosts(out)
        return jsonify({"hosts": hosts})

    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    mac = (body.get("mac") or "").strip().lower().replace("-", ":")
    ip = (body.get("ip") or "").strip()
    overwrite = bool(body.get("overwrite", False))

    if not re.match(r"^[a-zA-Z0-9_-]{1,32}$", name):
        return jsonify({"error": "Имя должно содержать только латиницу, цифры, - или _"}), 400
    if not app_mod.MAC_RE.match(mac):
        return jsonify({"error": "Некорректный MAC-адрес"}), 400
    router_ip = (app_mod.load_devices_config().get("router", {}).get("ip") or "").strip()
    r_parts = router_ip.split(".")
    lan_prefix = f"{r_parts[0]}.{r_parts[1]}.{r_parts[2]}." if len(r_parts) == 4 and all(p.isdigit() for p in r_parts) else None
    if not app_mod.IPV4_RE.match(ip) or not ipaddress.IPv4Address(ip).is_private or (lan_prefix and not ip.startswith(lan_prefix)):
        return jsonify({"error": "IP должен быть из приватной локальной подсети"}), 400
    last_octet = int(ip.rsplit(".", 1)[1])
    if last_octet in (0, 1, 255):
        return jsonify({"error": "Нельзя назначать сетевой адрес (.0), шлюз (.1) или broadcast (.255)"}), 400

    sec = re.sub(r"[^a-zA-Z0-9_]", "_", name.lower())
    if not app_mod.UCI_SEC_RE.match(sec):
        return jsonify({"error": "Некорректное имя секции"}), 400

    if not overwrite:
        existing_out, _, _ = app_mod.router.exec_cmd(f"uci -q get {shlex.quote(f'dhcp.{sec}')}", timeout=6)
        if existing_out.strip() == "host":
            return jsonify({"ok": False, "error": f"Запись '{sec}' уже существует (передайте overwrite=true для перезаписи)"}), 409

    cmd = (
        f"uci set {shlex.quote(f'dhcp.{sec}=host')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.name={name}')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.mac={mac}')} && "
        f"uci set {shlex.quote(f'dhcp.{sec}.ip={ip}')} && "
        f"uci commit dhcp && /etc/init.d/dnsmasq reload 2>&1"
    )
    out, err, code = app_mod.router.exec_cmd(cmd, timeout=12, slow=True, retry_policy="write")
    app_mod._invalidate_devices_cache()
    return jsonify({"ok": code == 0, "section": sec, "output": (out + err).strip()})


@bp.route("/api/dhcp/static/<section>", methods=["DELETE"])
def api_dhcp_static_delete(section):
    if not app_mod.UCI_SEC_RE.match(section):
        return jsonify({"error": "Некорректное имя секции"}), 400
    sec_ref = shlex.quote(f"dhcp.{section}")
    check, _, _ = app_mod.router.exec_cmd(f"uci -q get {sec_ref}", timeout=6)
    if check.strip() != "host":
        return jsonify({"error": "Секция не найдена"}), 404
    out, err, code = app_mod.router.exec_cmd(f"uci delete {sec_ref} && uci commit dhcp && /etc/init.d/dnsmasq reload 2>&1", timeout=12, slow=True, retry_policy="write")
    app_mod._invalidate_devices_cache()
    return jsonify({"ok": code == 0, "output": (out + err).strip()})


# ---------------- MODULE 9: BACKUPS CENTER ----------------
