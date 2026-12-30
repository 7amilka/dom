import hashlib
import hmac
import json
import os
import secrets
import logging
import sqlite3
import string
import threading
import time

import monitor
from common import BASE_DIR, write_json_atomic

AUTH_FILE = os.path.join(BASE_DIR, "auth.json")
PASSWORD_FILE = os.path.join(BASE_DIR, "admin-password.txt")
SESSION_COOKIE = "home_admin_session"
SESSION_TTL = 7 * 24 * 3600  # 7 days
PBKDF2_ITERS = 200_000
MIN_PASSWORD_LEN = 12

_auth_lock = threading.Lock()
_revoked_lock = threading.Lock()
_revoked_nonces = {}  # nonce -> exp_ts


class LoginRateLimiter:
    def __init__(self, max_attempts: int = 5, window_sec: int = 300):
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._attempts = {}  # ip -> [timestamps]

    def _prune(self, ip: str, now: float):
        cutoff = now - self.window_sec
        ts_list = [t for t in self._attempts.get(ip, []) if t > cutoff]
        if ts_list:
            self._attempts[ip] = ts_list
        else:
            self._attempts.pop(ip, None)
        return ts_list

    def check(self, ip: str):
        now = time.time()
        with self._lock:
            ts_list = self._prune(ip, now)
            if len(ts_list) >= self.max_attempts:
                retry_after = max(1, int(ts_list[0] + self.window_sec - now))
                return False, retry_after
            return True, 0

    def record_failure(self, ip: str):
        now = time.time()
        with self._lock:
            ts_list = self._prune(ip, now)
            ts_list.append(now)
            self._attempts[ip] = ts_list

    def reset(self, ip: str):
        with self._lock:
            self._attempts.pop(ip, None)


login_limiter = LoginRateLimiter(max_attempts=5, window_sec=300)


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        PBKDF2_ITERS,
    )
    return dk.hex()


def ensure_auth_initialized():
    os.makedirs(os.path.dirname(AUTH_FILE), exist_ok=True)
    with _auth_lock:
        if os.path.exists(AUTH_FILE):
            with open(AUTH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "salt" in data and "password_hash" in data and "session_secret" in data:
                return data

        alphabet = string.ascii_letters + string.digits
        initial_password = "".join(secrets.choice(alphabet) for _ in range(14))
        salt_hex = secrets.token_hex(16)
        pw_hash = _hash_password(initial_password, salt_hex)
        session_secret = secrets.token_hex(32)

        data = {
            "salt": salt_hex,
            "password_hash": pw_hash,
            "session_secret": session_secret,
            "updated_at": int(time.time()),
        }
        write_json_atomic(AUTH_FILE, data)
        # First-run bootstrap only if PASSWORD_FILE does not exist
        if not os.path.exists(PASSWORD_FILE):
            with open(PASSWORD_FILE, "w", encoding="utf-8") as f:
                f.write(initial_password + "\n")
        return data


def _load_auth():
    if not os.path.exists(AUTH_FILE):
        return ensure_auth_initialized()
    with open(AUTH_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def verify_password(password: str) -> bool:
    if not password:
        return False
    data = _load_auth()
    calc = _hash_password(password, data["salt"])
    return hmac.compare_digest(calc, data["password_hash"])


def change_password(current_password: str, new_password: str):
    if not verify_password(current_password):
        return False, "Неверный текущий пароль"
    if not new_password or len(new_password) < MIN_PASSWORD_LEN:
        return False, f"Новый пароль должен быть не короче {MIN_PASSWORD_LEN} символов"

    with _auth_lock:
        data = _load_auth()
        salt_hex = secrets.token_hex(16)
        pw_hash = _hash_password(new_password, salt_hex)
        data["salt"] = salt_hex
        data["password_hash"] = pw_hash
        # Rotate session_secret so all previous sessions are immediately invalidated
        data["session_secret"] = secrets.token_hex(32)
        data["updated_at"] = int(time.time())
        write_json_atomic(AUTH_FILE, data)

    with _revoked_lock:
        _revoked_nonces.clear()

    # Do NOT write plaintext password to admin-password.txt
    return True, "Пароль успешно изменён (старые сессии сброшены)"


def revoke_all_sessions():
    with _auth_lock:
        data = _load_auth()
        data["session_secret"] = secrets.token_hex(32)
        data["updated_at"] = int(time.time())
        write_json_atomic(AUTH_FILE, data)
    with _revoked_lock:
        _revoked_nonces.clear()


def _revoked_connect():
    # Same DB file as monitor.HISTORY_DB (tests redirect it to tmp_path).
    conn = sqlite3.connect(monitor.HISTORY_DB, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("CREATE TABLE IF NOT EXISTS revoked_sessions (nonce TEXT PRIMARY KEY, exp REAL NOT NULL)")
    return conn


def _cleanup_revoked_locked(now: float):
    expired = [n for n, exp in _revoked_nonces.items() if exp < now]
    for n in expired:
        _revoked_nonces.pop(n, None)


def revoke_session_token(token: str):
    if not token:
        return
    parts = token.split(":")
    if len(parts) != 4:
        return
    _, exp_str, nonce, _ = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return
    now = time.time()
    with _revoked_lock:
        _cleanup_revoked_locked(now)
        if exp >= now:
            _revoked_nonces[nonce] = exp
    try:
        conn = _revoked_connect()
        try:
            conn.execute("DELETE FROM revoked_sessions WHERE exp < ?", (now,))
            if exp >= now:
                conn.execute(
                    "INSERT OR REPLACE INTO revoked_sessions (nonce, exp) VALUES (?, ?)",
                    (nonce, float(exp)),
                )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        logging.getLogger("home_admin.auth").exception("Failed to persist revoked session")


def is_session_revoked(nonce: str) -> bool:
    """True if the session nonce was revoked (in-memory cache or SQLite, survives restarts)."""
    if not nonce:
        return False
    now = time.time()
    with _revoked_lock:
        _cleanup_revoked_locked(now)
        exp = _revoked_nonces.get(nonce)
        if exp is not None and exp >= now:
            return True
    try:
        conn = _revoked_connect()
        try:
            conn.execute("DELETE FROM revoked_sessions WHERE exp < ?", (now,))
            row = conn.execute(
                "SELECT exp FROM revoked_sessions WHERE nonce = ? AND exp >= ?",
                (nonce, now),
            ).fetchone()
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # Fail-closed: reject session when revocation storage cannot be verified
        logging.getLogger("home_admin.auth").error("Failed to read revoked sessions (fail-closed)", exc_info=True)
        return True
    if row:
        with _revoked_lock:
            _revoked_nonces[nonce] = row[0]
        return True
    return False


def create_session_token() -> str:
    data = _load_auth()
    exp = int(time.time()) + SESSION_TTL
    nonce = secrets.token_hex(12)
    payload = f"admin:{exp}:{nonce}"
    sig = hmac.new(
        bytes.fromhex(data["session_secret"]),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str) -> bool:
    if not token:
        return False
    parts = token.split(":")
    if len(parts) != 4:
        return False
    user, exp_str, nonce, sig = parts
    if user != "admin":
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    now = int(time.time())
    if exp < now:
        return False
    if is_session_revoked(nonce):
        return False
    data = _load_auth()
    payload = f"{user}:{exp_str}:{nonce}"
    expected = hmac.new(
        bytes.fromhex(data["session_secret"]),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def get_csrf_token_for_session(session_token: str) -> str:
    if not session_token:
        return ""
    parts = session_token.split(":")
    if len(parts) != 4:
        return ""
    nonce = parts[2]
    data = _load_auth()
    return hmac.new(
        bytes.fromhex(data["session_secret"]),
        f"csrf:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_csrf_token(session_token: str, csrf_token: str) -> bool:
    if not session_token or not csrf_token:
        return False
    expected = get_csrf_token_for_session(session_token)
    return bool(expected) and hmac.compare_digest(expected, str(csrf_token))


def create_login_csrf_token() -> str:
    data = _load_auth()
    bucket = int(time.time() // 3600)
    return hmac.new(
        bytes.fromhex(data["session_secret"]),
        f"login_csrf:{bucket}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_login_csrf_token(token: str) -> bool:
    if not token:
        return False
    data = _load_auth()
    now_bucket = int(time.time() // 3600)
    for bucket in (now_bucket, now_bucket - 1):
        expected = hmac.new(
            bytes.fromhex(data["session_secret"]),
            f"login_csrf:{bucket}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected, str(token)):
            return True
    return False
