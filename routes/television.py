"""LG webOS TV and Samsung H-series TV remote control routes."""

from flask import Blueprint, jsonify, request

import app as app_mod

bp = Blueprint("television", __name__)


@bp.route("/api/tv/lg/status")
def api_tv_lg_status():
    return jsonify(app_mod.tv_control.lg_status())


@bp.route("/api/tv/lg/pair", methods=["POST"])
def api_tv_lg_pair():
    ok, msg = app_mod.tv_control.lg_pair()
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@bp.route("/api/tv/lg/wol", methods=["POST"])
def api_tv_lg_wol():
    ok, res = app_mod.tv_control.lg_command("wol")
    return jsonify({"ok": ok, **res})


@bp.route("/api/tv/lg/power-off", methods=["POST"])
def api_tv_lg_power_off():
    ok, res = app_mod.tv_control.lg_command("power_off")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/volume", methods=["POST"])
def api_tv_lg_volume():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    if action not in ("vol_up", "vol_down", "mute", "ch_up", "ch_down"):
        return jsonify({"ok": False, "error": "Неизвестное действие громкости"}), 400
    ok, res = app_mod.tv_control.lg_command(action, body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/toast", methods=["POST"])
def api_tv_lg_toast():
    body = request.get_json(silent=True) or {}
    ok, res = app_mod.tv_control.lg_command("toast", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/inputs")
def api_tv_lg_inputs():
    ok, res = app_mod.tv_control.lg_command("inputs")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/input", methods=["POST"])
def api_tv_lg_set_input():
    body = request.get_json(silent=True) or {}
    ok, res = app_mod.tv_control.lg_command("set_input", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/apps")
def api_tv_lg_apps():
    ok, res = app_mod.tv_control.lg_command("apps")
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/lg/launch", methods=["POST"])
def api_tv_lg_launch():
    body = request.get_json(silent=True) or {}
    ok, res = app_mod.tv_control.lg_command("launch_app", body)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


# ---------------- UPGRADE 2: SAMSUNG TV (UE40H6410) ----------------

@bp.route("/api/tv/samsung/status")
def api_tv_samsung_status():
    return jsonify(app_mod.tv_control.samsung_status())


@bp.route("/api/tv/samsung/key", methods=["POST"])
def api_tv_samsung_key():
    key = ((request.get_json(silent=True) or {}).get("key") or "").strip().upper()
    ok, res = app_mod.tv_control.samsung_send_key(key)
    return jsonify({"ok": ok, **res}), (200 if ok else 400)


@bp.route("/api/tv/samsung/config", methods=["POST"])
def api_tv_samsung_config():
    body = request.get_json(silent=True) or {}
    ok, msg = app_mod.tv_control.samsung_update_config(body.get("samsung_token", ""), body.get("samsung_session_id", ""))
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


# ---------------- UPGRADE 5: TELEGRAM NOTIFICATIONS ----------------
