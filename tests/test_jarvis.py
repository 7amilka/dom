import subprocess
from unittest.mock import patch

import app as app_mod


def test_jarvis_empty_config_returns_400(auth_client, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(
        app_mod,
        "load_devices_config",
        lambda: {"jarvis": {"ips": [], "adb_port": 5555}},
    )
    with patch.object(app_mod.os.path, "exists", return_value=True):
        r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 400
    assert r.get_json()["ok"] is False


def test_jarvis_first_ip_down_second_ip_up(auth_client, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(
        app_mod,
        "load_devices_config",
        lambda: {"jarvis": {"ips": ["192.0.2.10", "192.0.2.11"], "adb_port": 5555}},
    )

    class _Res:
        returncode = 0
        stdout = "connected to 192.0.2.11:5555"
        stderr = ""

    def _tcp(ip, port, timeout=1.0):
        return ip == "192.0.2.11"

    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod, "tcp_check", side_effect=_tcp), \
         patch.object(app_mod.subprocess, "run", return_value=_Res()) as m:
        r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    assert data["target"] == "192.0.2.11:5555"
    assert m.call_count == 2


def test_jarvis_missing_adb_returns_500(auth_client, isolated_env, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(app_mod, "ADB_EXE", str(isolated_env["tmp_path"] / "nonexistent_adb.exe"))
    r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 500
    assert r.get_json()["ok"] is False


def test_jarvis_adb_connect_failure_returns_502_and_skips_reboot(auth_client, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(
        app_mod,
        "load_devices_config",
        lambda: {"jarvis": {"ips": ["192.0.2.10"], "adb_port": 5555}},
    )

    class _FailConnect:
        returncode = 0
        stdout = "unable to connect to 192.0.2.10:5555"
        stderr = ""

    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod, "tcp_check", return_value=True), \
         patch.object(app_mod.subprocess, "run", return_value=_FailConnect()) as m:
        r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 502
    assert r.get_json()["ok"] is False
    assert m.call_count == 1  # Must not invoke reboot when connect failed


def test_jarvis_adb_timeout_returns_504(auth_client, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(
        app_mod,
        "load_devices_config",
        lambda: {"jarvis": {"ips": ["192.0.2.10"], "adb_port": 5555}},
    )

    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod, "tcp_check", return_value=True), \
         patch.object(app_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="adb", timeout=6)):
        r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 504
    assert r.get_json()["ok"] is False
