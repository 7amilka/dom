import os
import re
from pathlib import Path
import paths
import monitor
import router_client


def test_get_logout_not_allowed(auth_client):
    client, _ = auth_client
    r = client.get("/logout")
    assert r.status_code == 405


def test_csrf_and_origin_and_content_type_enforced(auth_client):
    client, csrf = auth_client

    # Missing CSRF token -> 403
    r = client.post("/api/router/reboot", json={"confirm": True})
    assert r.status_code == 403

    # Wrong Origin -> 403
    r = client.post(
        "/api/router/reboot",
        json={"confirm": True},
        headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
    )
    assert r.status_code == 403

    # Non-JSON Content-Type on /api/* -> 415
    r = client.post(
        "/api/router/reboot",
        data="confirm=1",
        content_type="application/x-www-form-urlencoded",
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 415


def test_security_headers_present(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Referrer-Policy") == "same-origin"
    assert "default-src 'self'" in (r.headers.get("Content-Security-Policy") or "")


def test_backups_download_blocks_traversal(auth_client):
    client, _ = auth_client
    for bad in ("../auth.json", "..\\auth.json", "foo.txt", "sub/passwd.tar.gz", "evil.tar.gz.bak"):
        r = client.get(f"/api/backups/download/{bad}")
        assert r.status_code in (400, 404)


def test_telegram_html_escaping():
    msg = monitor.format_unknown_device_alert({
        "name": "<script>alert(1)</script>",
        "ip": "192.168.1.99",
        "mac": "aa:bb:cc:dd:ee:ff",
        "vendor": "ACME & <Co>",
    })
    assert "<script>" not in msg
    assert "&lt;script&gt;" in msg
    assert "ACME &amp; &lt;Co&gt;" in msg


def test_no_inline_dynamic_onclick_in_app_js():
    js_path = str(paths.STATIC_DIR / "app.js")
    with open(js_path, "r", encoding="utf-8") as _f:
        src = _f.read()
    matches = re.findall(r'onclick="[^"]*\$\{esc\(', src)
    assert matches == [], f"Found unsafe inline onclick interpolations: {matches}"


def test_router_client_uses_reject_policy_source():
    with open(router_client.__file__, "r", encoding="utf-8") as _f:
        src = _f.read()
    assert "AutoAddPolicy" not in src
    assert "RejectPolicy" in src



# ---------------- LOGIN ORIGIN CHECKS ----------------



def _login_form(client):
    r = client.get("/login")
    assert r.status_code == 200
    import re as _re
    m = _re.search(r'name="csrf_token" value="([^"]+)"', r.get_data(as_text=True))
    assert m
    return m.group(1)


def test_login_page_referrer_policy_same_origin(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert r.headers.get("Referrer-Policy") == "same-origin"


def test_login_with_matching_origin_not_403(client, isolated_env):
    tok = _login_form(client)
    r = client.post(
        "/login",
        data={"password": isolated_env["password"], "csrf_token": tok},
        headers={"Origin": "http://localhost"},
        base_url="http://localhost",
    )
    assert r.status_code != 403
    assert r.status_code in (200, 302)


def test_login_with_default_port_origin_not_403(client, isolated_env):
    tok = _login_form(client)
    r = client.post(
        "/login",
        data={"password": "wrong-password", "csrf_token": tok},
        headers={"Origin": "http://localhost:80"},
        base_url="http://localhost",
    )
    assert r.status_code != 403


def test_login_origin_null_same_origin_allowed(client):
    tok = _login_form(client)
    r = client.post(
        "/login",
        data={"password": "wrong-password", "csrf_token": tok},
        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code != 403
    assert r.status_code == 401


def test_login_origin_null_cross_site_or_missing_rejected(client, isolated_env):
    tok = _login_form(client)
    for hdrs in ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, {"Origin": "NULL"}):
        r = client.post(
            "/login",
            data={"password": isolated_env["password"], "csrf_token": tok},
            headers=hdrs,
        )
        assert r.status_code == 403, hdrs
        assert r.get_json()["error"] == "Недопустимый Origin"


def test_login_evil_origin_rejected(client, isolated_env):
    tok = _login_form(client)
    r = client.post(
        "/login",
        data={"password": isolated_env["password"], "csrf_token": tok},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 403



# ---------------- AUDIT #3 SECURITY & HARDENING TESTS ----------------

import sqlite3 as _sqlite3
from unittest.mock import patch as _patch
import auth as _auth3
import tv_control as _tv3


def test_no_static_onclick_or_inline_scripts_in_templates():
    base = str(paths.PROJECT_DIR)
    for rel in (os.path.join("templates", "index.html"), os.path.join("templates", "login.html")):
        with open(os.path.join(base, rel), "r", encoding="utf-8") as _f:
            txt = _f.read()
        assert "onclick=" not in txt.lower(), f"Found onclick= in {rel}"
        # Every <script> tag must have a src attribute and empty body (no inline script)
        for m in re.finditer(r"<script([^>]*)>(.*?)<\/script>", txt, re.S | re.I):
            attrs, body = m.group(1), m.group(2).strip()
            assert "src=" in attrs.lower(), f"Inline script without src in {rel}"
            assert body == "", f"Non-empty inline script body in {rel}"


def test_csp_script_src_has_no_unsafe_inline(client):
    r = client.get("/login")
    csp = r.headers.get("Content-Security-Policy") or ""
    m = re.search(r"script-src\s+([^;]+)", csp)
    assert m, f"Missing script-src in CSP: {csp}"
    script_src = m.group(1).strip()
    assert "'self'" in script_src
    assert "'unsafe-inline'" not in script_src


def test_is_session_revoked_fails_closed_on_sqlite_error(isolated_env, monkeypatch):
    tok = _auth3.create_session_token()
    assert _auth3.verify_session_token(tok) is True
    _auth3._revoked_nonces.clear()

    def _broken_connect():
        raise _sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(_auth3, "_revoked_connect", _broken_connect)
    assert _auth3.is_session_revoked(tok.split(":")[2]) is True
    assert _auth3.verify_session_token(tok) is False


def test_router_ssh_uses_ed25519_and_no_plaintext_password():
    for path in (
        str(paths.PROJECT_DIR / "router_client.py"),
        str(paths.AX3000T_DIR / "backup_router.py"),
        str(paths.AX3000T_DIR / "router_ssh.py"),
    ):
        with open(path, "r", encoding="utf-8") as _f:
            src = _f.read()
        assert "Ed25519Key" in src, path
        assert "RejectPolicy" in src, path
        assert "AutoAddPolicy" not in src, path
        assert not re.search(r'password\s*=\s*["\'][^"\']+["\']', src), path


def test_no_hardcoded_lan_ips_or_macs_in_ui_and_tv():
    ip_re = re.compile(r"\b192\.168\.\d+\.\d+\b|\b100\.\d+\.\d+\.\d+\b")
    mac_re = re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b")
    for rel in (
        Path("templates") / "index.html",
        Path("templates") / "login.html",
        Path("static") / "app.js",
        Path("static") / "js" / "home-health.js",
        Path("static") / "js" / "network-quality.js",
        Path("static") / "js" / "scenarios.js",
        Path("tv_control.py"),
    ):
        txt = (paths.PROJECT_DIR / rel).read_text(encoding="utf-8")
        assert not ip_re.search(txt), f"Hardcoded LAN IP found in {rel}"
        assert not mac_re.search(txt), f"Hardcoded MAC found in {rel}"


def test_lg_errors_do_not_leak_raw_exception(isolated_env):
    with _patch.object(_tv3, "lg_status", return_value={"online": True, "paired": True, "ip": "192.0.2.2", "mac": "02:00:00:00:00:02"}), \
         _patch.object(_tv3, "_run_lg_coro", side_effect=RuntimeError("INTERNAL_SECRET_DETAIL")):
        ok1, msg1 = _tv3.lg_pair()
        assert ok1 is False and "INTERNAL_SECRET_DETAIL" not in msg1
        ok2, res2 = _tv3.lg_command("power_off")
        assert ok2 is False and "INTERNAL_SECRET_DETAIL" not in res2["error"]
