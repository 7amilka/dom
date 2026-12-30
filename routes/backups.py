"""Router backups list, run, download, and passport verification routes."""

import os
import re
import sys
from flask import Blueprint, jsonify, send_from_directory

import app as app_mod
from services import backup_store

bp = Blueprint("backups", __name__)


def _get_next_backup_run():
    try:
        res = app_mod.subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-ScheduledTaskInfo -TaskName 'AX3000T_Weekly_Backup' -ErrorAction SilentlyContinue).NextRunTime.ToString('dd.MM.yyyy HH:mm')"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return (res.stdout or "").strip() or "Не запланировано"
    except Exception:
        return "Неизвестно"


@bp.route("/api/backups")
def api_backups():
    files = backup_store.list_backups(app_mod.BACKUPS_DIR)
    return jsonify({
        "backups": files,
        "next_run": _get_next_backup_run(),
        "directory": app_mod.BACKUPS_DIR,
    })


@bp.route("/api/backups/run", methods=["POST"])
def api_backups_run():
    if not app_mod.os.path.exists(app_mod.BACKUP_SCRIPT):
        return jsonify({"ok": False, "error": "Скрипт backup_router.py не найден"}), 500
    res = app_mod.subprocess.run(
        [sys.executable, app_mod.BACKUP_SCRIPT],
        capture_output=True,
        text=True,
        timeout=70,
        creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    ok = res.returncode == 0
    out = (res.stdout + res.stderr).strip()
    try:
        app_mod.monitor.record_system_event(
            category="backup",
            severity="info" if ok else "error",
            title="Резервная копия роутера создана" if ok else "Ошибка создания резервной копии роутера",
            details=out[:300],
        )
    except Exception:
        pass
    return jsonify({"ok": ok, "output": out})


@bp.route("/api/backups/download/<path:filename>")
def api_backups_download(filename):
    safe = os.path.basename(filename)
    if safe != filename or not safe.endswith(".tar.gz") or not re.match(r"^[a-zA-Z0-9._-]+\.tar\.gz$", safe):
        return jsonify({"error": "Недопустимое имя файла"}), 400
    full = os.path.join(app_mod.BACKUPS_DIR, safe)
    if not os.path.isfile(full):
        return jsonify({"error": "Файл не найден"}), 404
    return send_from_directory(app_mod.BACKUPS_DIR, safe, as_attachment=True)


@bp.route("/api/backups/verify/<path:filename>")
def api_backups_verify(filename):
    safe = os.path.basename(filename)
    if safe != filename or not safe.endswith(".tar.gz") or not re.match(r"^[a-zA-Z0-9._-]+\.tar\.gz$", safe):
        return jsonify({"ok": False, "error": "Недопустимое имя файла"}), 400
    passport = backup_store.get_backup_passport(app_mod.BACKUPS_DIR, safe)
    if passport is None:
        return jsonify({"ok": False, "error": "Файл не найден"}), 404
    return jsonify({"ok": passport["status"] in ("verified", "legacy"), **passport})
