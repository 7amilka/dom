import logging
import os
import sys
import tempfile
from pathlib import Path
import pytest

BASE_DIR = str(Path(__file__).resolve().parent.parent)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Isolate data dir BEFORE importing any project module so tests never touch real user files
_PYTEST_BOOT_DATA_DIR = tempfile.mkdtemp(prefix="home_admin_pytest_boot_")
os.environ["HOME_ADMIN_DATA_DIR"] = _PYTEST_BOOT_DATA_DIR

# Prevent pytest runs from writing into the live server.log via setup_logging()
_root_logger = logging.getLogger("home_admin")
if not _root_logger.handlers:
    _root_logger.addHandler(logging.NullHandler())
    _root_logger.propagate = False

import auth
import common
import monitor
import tv_control
import app as app_mod


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    """Isolate auth, sqlite db, notifications, tv config, devices, speedtest & backups in tmp_path."""
    auth_file = str(tmp_path / "auth.json")
    pw_file = str(tmp_path / "admin-password.txt")
    db_file = str(tmp_path / "history.db")
    notif_file = str(tmp_path / "notifications.json")
    tv_file = str(tmp_path / "tv_config.json")
    devices_file = str(tmp_path / "devices.json")
    speed_file = str(tmp_path / "speedtest_history.json")
    backups_dir = str(tmp_path / "backups")
    os.makedirs(backups_dir, exist_ok=True)

    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "PASSWORD_FILE", pw_file)
    monkeypatch.setattr(monitor, "HISTORY_DB", db_file)
    monkeypatch.setattr(common, "LOG_FILE", str(tmp_path / "server.log"))
    monkeypatch.setattr(common, "DEVICES_FILE", devices_file)
    monkeypatch.setattr(monitor, "NOTIF_FILE", notif_file)
    monkeypatch.setattr(monitor, "_initialized_db_path", None)
    monkeypatch.setattr(tv_control, "TV_CONFIG_FILE", tv_file)
    monkeypatch.setattr(app_mod, "SPEEDTEST_FILE", speed_file)
    monkeypatch.setattr(app_mod, "BACKUPS_DIR", backups_dir)

    # Reset in-memory state
    monitor.stop_monitor()
    auth._revoked_nonces.clear()
    auth.login_limiter._attempts.clear()
    app_mod._stats_buffer.clear()
    app_mod._prev_cpu = None
    app_mod._prev_net = None
    app_mod.snapshots.clear()
    app_mod._invalidate_devices_cache()
    monitor._last_alert_ts.clear()
    monitor._wan_is_down = False
    monitor._last_sleep_gap = None

    # Initialize auth with a known test password (12+ chars)
    auth.ensure_auth_initialized()
    with open(pw_file, "r", encoding="utf-8") as _f:
        initial_pw = _f.read().strip()
    os.remove(pw_file)  # Remove bootstrap file to verify change_password never recreates it

    monitor.init_db(force=True)
    yield {
        "tmp_path": tmp_path,
        "password": initial_pw,
        "auth_file": auth_file,
        "pw_file": pw_file,
        "db_file": db_file,
        "devices_file": devices_file,
        "backups_dir": backups_dir,
    }
    monitor.stop_monitor()


@pytest.fixture()
def client(isolated_env):
    app_mod.app.config["TESTING"] = True
    with app_mod.app.test_client() as c:
        yield c


@pytest.fixture()
def auth_client(client, isolated_env):
    login_csrf = auth.create_login_csrf_token()
    resp = client.post(
        "/login",
        json={"password": isolated_env["password"]},
        headers={"X-CSRF-Token": login_csrf},
    )
    assert resp.status_code == 200
    csrf_token = resp.get_json()["csrf_token"]
    return client, csrf_token
