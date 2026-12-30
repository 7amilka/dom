
import io
import logging
import os
import re
import sqlite3
import time
from unittest.mock import patch

from werkzeug.exceptions import HTTPException, MethodNotAllowed, NotFound

import app as app_mod
import auth as auth_mod
import common as common_mod
import monitor as mon

import paths

BASE = str(paths.PROJECT_DIR)
Q = chr(34) + chr(39) + chr(96)


def _route_exists(path: str) -> bool:
    adapter = app_mod.app.url_map.bind("localhost")
    try:
        adapter.match(path, method="GET")
        return True
    except MethodNotAllowed:
        return True
    except (NotFound, HTTPException):
        return False


def test_every_frontend_api_url_matches_flask_route():
    lit_re = re.compile("[" + Q + "](/api/[^" + Q + r"\s]*)[" + Q + "]")
    concat_re = re.compile("[" + Q + "](/api/[^" + Q + r"\s]*/)[" + Q + r"]\s*\+")
    urls = set()
    for rel in (os.path.join("static", "app.js"), os.path.join("templates", "index.html")):
        with open(os.path.join(BASE, rel), "r", encoding="utf-8") as _f:
            src = _f.read()
        urls.update(m.group(1) for m in lit_re.finditer(src))
        urls.update(m.group(1) + "sample" for m in concat_re.finditer(src))
    assert urls, "No /api/ URLs found in frontend"
    missing = []
    for u in sorted(urls):
        path = re.sub(r"\$\{[^}]+\}", "1", u.split("?", 1)[0])
        if path.endswith("/"):
            path += "sample"
        if not _route_exists(path):
            missing.append(u)
    assert missing == [], f"Frontend calls routes missing in app.url_map: {missing}"
    assert "/api/actions/jarvis/reboot" in urls
    assert "/api/actions/jarvis-reboot" not in urls


def test_secret_mask_filter_masks_traceback_exc_info():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(common_mod.SecretMaskFilter())
    lg = logging.getLogger("home_admin.masktest")
    lg.handlers = [handler]
    lg.propagate = False
    lg.setLevel(logging.INFO)
    secret = "SuperSecretValue123"
    try:
        raise RuntimeError(f"login failed password={secret} home_admin_session=abc.def.ghi")
    except RuntimeError:
        lg.error("boom password=%s", secret, exc_info=True)
    out = stream.getvalue()
    assert secret not in out
    assert "abc.def.ghi" not in out
    assert "[REDACTED]" in out
    assert "RuntimeError" in out


def test_revoked_session_persists_after_memory_cache_clear(isolated_env):
    tok = auth_mod.create_session_token()
    assert auth_mod.verify_session_token(tok) is True
    auth_mod.revoke_session_token(tok)
    assert auth_mod.verify_session_token(tok) is False

    auth_mod._revoked_nonces.clear()  # simulate panel restart
    assert auth_mod.is_session_revoked(tok.split(":")[2]) is True
    assert auth_mod.verify_session_token(tok) is False

    conn = sqlite3.connect(isolated_env["db_file"])
    try:
        rows = conn.execute("SELECT nonce, exp FROM revoked_sessions").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert os.path.normcase(os.path.dirname(isolated_env["db_file"])) == os.path.normcase(str(isolated_env["tmp_path"]))


def test_revoked_sessions_pruned_when_expired(isolated_env):
    conn = sqlite3.connect(isolated_env["db_file"])
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS revoked_sessions (nonce TEXT PRIMARY KEY, exp REAL NOT NULL)")
        conn.execute("INSERT OR REPLACE INTO revoked_sessions (nonce, exp) VALUES ('expirednonce', ?)", (time.time() - 10,))
        conn.commit()
    finally:
        conn.close()
    assert auth_mod.is_session_revoked("expirednonce") is False
    conn = sqlite3.connect(isolated_env["db_file"])
    try:
        left = conn.execute("SELECT COUNT(*) FROM revoked_sessions WHERE nonce='expirednonce'").fetchone()[0]
    finally:
        conn.close()
    assert left == 0


def test_logout_persists_revocation_across_restart(auth_client):
    client, csrf = auth_client
    cookie = client.get_cookie(auth_mod.SESSION_COOKIE)
    assert cookie is not None
    r = client.post("/logout", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code in (200, 302)
    auth_mod._revoked_nonces.clear()
    assert auth_mod.verify_session_token(cookie.value) is False


def test_logout_all_invalidates_session(auth_client):
    client, csrf = auth_client
    cookie = client.get_cookie(auth_mod.SESSION_COOKIE)
    r = client.post("/api/auth/logout-all", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    assert auth_mod.verify_session_token(cookie.value) is False
    assert client.get("/api/health").status_code == 401


def test_health_endpoint(auth_client):
    client, _ = auth_client
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.get_json()
    for key in ("monitor_ok", "monitor_alive", "last_monitor_ok_ts", "last_monitor_error", "age_sec"):
        assert key in data


def test_jarvis_reboot_route_mocked(auth_client, monkeypatch):
    client, csrf = auth_client
    monkeypatch.setattr(
        app_mod,
        "load_devices_config",
        lambda: {"jarvis": {"ips": ["192.0.2.10"], "adb_port": 5555}},
    )

    class _Res:
        returncode = 0
        stdout = "ok"
        stderr = ""

    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod, "tcp_check", return_value=True), \
         patch.object(app_mod.subprocess, "run", return_value=_Res()) as m:
        r = client.post("/api/actions/jarvis/reboot", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    assert m.call_count == 2
    assert client.post("/api/actions/jarvis-reboot", json={}, headers={"X-CSRF-Token": csrf}).status_code == 404


def test_forwarded_proto_trusted_only_from_loopback():
    with app_mod.app.test_request_context("/", headers={"X-Forwarded-Proto": "https"}, environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        assert app_mod._is_https_request() is True
    with app_mod.app.test_request_context("/", headers={"X-Forwarded-Proto": "https"}, environ_base={"REMOTE_ADDR": "10.9.8.7"}):
        assert app_mod._is_https_request() is False


def test_schema_user_version_set_to_2(isolated_env):
    conn = sqlite3.connect(isolated_env["db_file"])
    try:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] >= 2
    finally:
        conn.close()


def test_telegram_retries_on_5xx_but_not_on_4xx(isolated_env, monkeypatch):
    common_mod.write_json_atomic(mon.NOTIF_FILE, {"enabled": True, "bot_token": "123456789:TESTTESTTESTTESTTESTTEST", "chat_id": "1", "log": []})
    monkeypatch.setattr(mon.time, "sleep", lambda s: None)

    class _Resp:
        def __init__(self, code, ok=False):
            self.status_code = code
            self._ok = ok

        def json(self):
            return {"ok": self._ok}

    calls = {"n": 0}

    def post_5xx(*a, **k):
        calls["n"] += 1
        return _Resp(200, True) if calls["n"] == 3 else _Resp(502)

    with patch.object(mon.requests, "post", side_effect=post_5xx):
        ok, _ = mon.send_telegram("hi", force=True)
    assert ok is True and calls["n"] == 3

    calls["n"] = 0

    def post_4xx(*a, **k):
        calls["n"] += 1
        return _Resp(400)

    with patch.object(mon.requests, "post", side_effect=post_4xx):
        ok, _ = mon.send_telegram("hi", force=True)
    assert ok is False and calls["n"] == 1


def test_default_devices_have_no_real_lan_addresses():
    blob = repr(common_mod._DEFAULT_DEVICES).replace("127.0.0.1", "")
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", blob)
    assert not re.search(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", blob)


def test_samsung_error_does_not_leak_exception_details():
    import tv_control
    with open(tv_control.__file__, "r", encoding="utf-8") as _f:
        src = _f.read()
    assert "Детали: {last_err}" not in src



# ---------------- CHECKLIST: backups/run, diag/ping, diag/nslookup, wol, mask ----------------

import subprocess as _subprocess


class _Proc:
    def __init__(self, rc=0, out=b"", err=b""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _post(auth_client, url, body):
    client, csrf = auth_client
    return client.post(url, json=body, headers={"X-CSRF-Token": csrf})


def test_backups_run_success_mocked(auth_client):
    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod.subprocess, "run", return_value=_Proc(0, "OK: backup created", "")) as m:
        r = _post(auth_client, "/api/backups/run", {})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    assert "backup created" in data["output"]
    assert m.call_args[1].get("timeout") == 70


def test_backups_run_failure_returns_json(auth_client):
    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod.subprocess, "run", return_value=_Proc(1, "", "ERROR: sysupgrade failed")):
        r = _post(auth_client, "/api/backups/run", {})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is False
    assert "sysupgrade failed" in data["output"]


def test_backups_run_timeout_returns_clean_json(auth_client):
    with patch.object(app_mod.os.path, "exists", return_value=True), \
         patch.object(app_mod.subprocess, "run", side_effect=_subprocess.TimeoutExpired(cmd="backup", timeout=70)):
        r = _post(auth_client, "/api/backups/run", {})
    assert r.status_code in (500, 503, 504)
    assert r.is_json
    data = r.get_json()
    assert data["ok"] is False
    assert "Traceback" not in r.get_data(as_text=True)


def test_backups_run_missing_script(auth_client):
    with patch.object(app_mod, "BACKUP_SCRIPT", r"C:\nonexistent\backup_router.py"), \
         patch.object(app_mod.subprocess, "run") as m:
        r = _post(auth_client, "/api/backups/run", {})
    assert r.status_code == 500
    assert r.get_json()["ok"] is False
    m.assert_not_called()


def test_diag_ping_valid_targets_mocked(auth_client):
    for target in ("192.0.2.10", "router.lan", "ya.ru"):
        with patch.object(app_mod.subprocess, "run", return_value=_Proc(0, b"Reply from host: bytes=32 time=3ms TTL=64", b"")) as m:
            r = _post(auth_client, "/api/diag/ping", {"target": target})
        assert r.status_code == 200
        data = r.get_json()
        assert data["ok"] is True
        assert "time=3ms" in data["output"]
        assert m.call_args[0][0] == ["ping", "-n", "4", "-w", "1500", target]


def test_diag_ping_rejects_invalid_and_injection(auth_client):
    for bad in ("", "ya.ru; reboot", "1.1.1.1 && dir", "$(whoami)", "a b", "-n", "host|calc", "../../x", "a" * 130):
        with patch.object(app_mod.subprocess, "run") as m:
            r = _post(auth_client, "/api/diag/ping", {"target": bad})
        assert r.status_code == 400, bad
        m.assert_not_called()


def test_diag_nslookup_valid_mocked(auth_client):
    with patch.object(app_mod.subprocess, "run", return_value=_Proc(0, "Name: example.com\nAddress: 192.0.2.1", "")) as m:
        r = _post(auth_client, "/api/diag/nslookup", {"domain": "example.com", "dns": "1.1.1.1"})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True and data["domain"] == "example.com" and data["dns"] == "1.1.1.1"
    assert m.call_args[0][0] == ["nslookup", "example.com", "1.1.1.1"]


def test_diag_nslookup_rejects_invalid_injection_and_dns(auth_client):
    for bad in ("", "example.com; reboot", "a b.com", "$(id)", "x|y", "d" * 130):
        with patch.object(app_mod.subprocess, "run") as m:
            r = _post(auth_client, "/api/diag/nslookup", {"domain": bad})
        assert r.status_code == 400, bad
        m.assert_not_called()
    with patch.object(app_mod.subprocess, "run") as m:
        r = _post(auth_client, "/api/diag/nslookup", {"domain": "example.com", "dns": "9.9.9.9"})
    assert r.status_code == 400
    m.assert_not_called()


def test_wol_valid_mac_mocked(auth_client):
    import tv_control
    with patch.object(tv_control, "send_wol") as m:
        r = _post(auth_client, "/api/actions/wol", {"mac": "02:00:00:00:00:01"})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    m.assert_called_once_with("02:00:00:00:00:01")


def test_wol_rejects_invalid_mac(auth_client):
    import tv_control
    for bad in ("zz:zz:zz:zz:zz:zz", "02:00:00:00:00", "02:00:00:00:00:01; reboot", "02-00-00-00-00-01 && x", "$(x)"):
        with patch.object(tv_control, "send_wol") as m:
            r = _post(auth_client, "/api/actions/wol", {"mac": bad})
        assert r.status_code == 400, bad
        m.assert_not_called()


def test_secret_mask_filter_masks_normal_message():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(common_mod.SecretMaskFilter())
    lg = logging.getLogger("home_admin.masktest.normal")
    lg.handlers = [handler]
    lg.propagate = False
    lg.setLevel(logging.INFO)
    lg.info("cfg password=%s session_secret=%s home_admin_session=%s", "PlainPw123", "deadbeefsecret", "tok.en.value")
    lg.info("telegram bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 called")
    out = stream.getvalue()
    for secret in ("PlainPw123", "deadbeefsecret", "tok.en.value", "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"):
        assert secret not in out
    assert "[REDACTED]" in out
