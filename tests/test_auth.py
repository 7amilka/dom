import os
import time
import auth


def test_password_verify_and_change_rotates_secret_without_plaintext_file(isolated_env):
    old_pw = isolated_env["password"]
    assert auth.verify_password(old_pw) is True
    assert auth.verify_password("wrong-password") is False

    old_token = auth.create_session_token()
    assert auth.verify_session_token(old_token) is True

    # Too short (<12 chars) rejected
    ok, msg = auth.change_password(old_pw, "short12345")
    assert ok is False
    assert "12" in msg

    # Valid 12+ chars succeeds, rotates session_secret, and does NOT create admin-password.txt
    new_pw = "StrongPass123456!"
    ok, _ = auth.change_password(old_pw, new_pw)
    assert ok is True
    assert not os.path.exists(isolated_env["pw_file"])
    assert auth.verify_password(new_pw) is True
    assert auth.verify_password(old_pw) is False
    # Old session invalidated!
    assert auth.verify_session_token(old_token) is False


def test_session_expiry_tamper_and_revocation(isolated_env, monkeypatch):
    tok = auth.create_session_token()
    assert auth.verify_session_token(tok) is True

    # Tampered signature rejected
    parts = tok.split(":")
    bad_tok = ":".join(parts[:3] + ["0" * 64])
    assert auth.verify_session_token(bad_tok) is False

    # Revoked token rejected
    auth.revoke_session_token(tok)
    assert auth.verify_session_token(tok) is False

    # Expired token rejected
    tok2 = auth.create_session_token()
    future = time.time() + auth.SESSION_TTL + 10
    monkeypatch.setattr(time, "time", lambda: future)
    assert auth.verify_session_token(tok2) is False


def test_login_rate_limiting(client, isolated_env):
    csrf = auth.create_login_csrf_token()
    for _ in range(5):
        r = client.post("/login", json={"password": "wrong-password"}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 401

    # 6th attempt blocked with 429 + Retry-After
    r6 = client.post("/login", json={"password": isolated_env["password"]}, headers={"X-CSRF-Token": csrf})
    assert r6.status_code == 429
    assert "Retry-After" in r6.headers


def test_change_password_api_keeps_caller_logged_in(auth_client, isolated_env):
    client, csrf = auth_client
    r = client.post(
        "/api/auth/change-password",
        json={"current_password": isolated_env["password"], "new_password": "NewStrongPassword99!"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    new_csrf = data["csrf_token"]
    assert new_csrf != csrf

    # Caller stays authenticated with fresh cookie + new CSRF
    r2 = client.post("/api/auth/logout-all", json={}, headers={"X-CSRF-Token": new_csrf})
    assert r2.status_code == 200
