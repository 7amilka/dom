"""Centralized, portable path resolution for the Home Admin panel."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_DIR: Path = Path(__file__).resolve().parent


def resolve_data_dir(project_dir: Path | None = None) -> Path:
    base = Path(project_dir).resolve() if project_dir is not None else PROJECT_DIR
    env_val = (os.environ.get("HOME_ADMIN_DATA_DIR") or "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return base


def resolve_ax3000t_dir(project_dir: Path | None = None) -> Path:
    base = Path(project_dir).resolve() if project_dir is not None else PROJECT_DIR
    env_val = (os.environ.get("HOME_ADMIN_AX3000T_DIR") or "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    local_candidate = base / "ax3000t"
    if local_candidate.exists():
        return local_candidate.resolve()
    return (base.parent / "ax3000t").resolve()


def build_paths(
    project_dir: Path | None = None,
    data_dir: Path | None = None,
    ax3000t_dir: Path | None = None,
) -> dict[str, Path]:
    proj = Path(project_dir).resolve() if project_dir is not None else PROJECT_DIR
    data = Path(data_dir).expanduser().resolve() if data_dir is not None else resolve_data_dir(proj)
    ax = Path(ax3000t_dir).expanduser().resolve() if ax3000t_dir is not None else resolve_ax3000t_dir(proj)
    adb_env = (os.environ.get("HOME_ADMIN_ADB_EXE") or "").strip()
    adb_exe = Path(adb_env).expanduser() if adb_env else Path(r"C:\lite-kit\tools\adb.exe")
    return {
        "PROJECT_DIR": proj,
        "DATA_DIR": data,
        "TEMPLATES_DIR": proj / "templates",
        "STATIC_DIR": proj / "static",
        "DEVICES_FILE": data / "devices.json",
        "HISTORY_DB": data / "history.db",
        "LOG_FILE": data / "server.log",
        "AUTH_FILE": data / "auth.json",
        "PASSWORD_FILE": data / "admin-password.txt",
        "NOTIF_FILE": data / "notifications.json",
        "SPEEDTEST_FILE": data / "speedtest_history.json",
        "TV_CONFIG_FILE": data / "tv_config.json",
        "ROUTER_KEY_FILE": data / "router_ed25519",
        "ROUTER_KNOWN_HOSTS_FILE": data / "router_known_hosts",
        "PID_FILE": data / "panel.pid",
        "AX3000T_DIR": ax,
        "BACKUPS_DIR": ax / "backups" / "auto",
        "BACKUP_SCRIPT": ax / "backup_router.py",
        "ADB_EXE": adb_exe,
    }


_P = build_paths()

DATA_DIR: Path = _P["DATA_DIR"]
TEMPLATES_DIR: Path = _P["TEMPLATES_DIR"]
STATIC_DIR: Path = _P["STATIC_DIR"]
DEVICES_FILE: Path = _P["DEVICES_FILE"]
HISTORY_DB: Path = _P["HISTORY_DB"]
LOG_FILE: Path = _P["LOG_FILE"]
AUTH_FILE: Path = _P["AUTH_FILE"]
PASSWORD_FILE: Path = _P["PASSWORD_FILE"]
NOTIF_FILE: Path = _P["NOTIF_FILE"]
SPEEDTEST_FILE: Path = _P["SPEEDTEST_FILE"]
TV_CONFIG_FILE: Path = _P["TV_CONFIG_FILE"]
ROUTER_KEY_FILE: Path = _P["ROUTER_KEY_FILE"]
ROUTER_KNOWN_HOSTS_FILE: Path = _P["ROUTER_KNOWN_HOSTS_FILE"]
PID_FILE: Path = _P["PID_FILE"]
AX3000T_DIR: Path = _P["AX3000T_DIR"]
BACKUPS_DIR: Path = _P["BACKUPS_DIR"]
BACKUP_SCRIPT: Path = _P["BACKUP_SCRIPT"]
ADB_EXE: Path = _P["ADB_EXE"]
