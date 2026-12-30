"""SQLite-backed Telegram notification outbox with retry, dedup, and WAN coalescing."""

from __future__ import annotations

import datetime
import logging
import sqlite3
import threading
import time
from typing import Callable

logger = logging.getLogger("home_admin.notifications")

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TTL_SEC = 3600.0
DEFAULT_QUEUE_CAP = 100
BACKOFF_BASE_SEC = 5.0
BACKOFF_MAX_SEC = 300.0


def ensure_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedup_key TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'info',
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            created_at REAL NOT NULL,
            next_attempt_at REAL NOT NULL,
            last_error TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_status_next ON notification_outbox (status, next_attempt_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_dedup_status ON notification_outbox (dedup_key, status)"
    )


class NotificationOutbox:
    """Durable SQLite outbox with single background delivery worker."""

    def __init__(
        self,
        db_path_getter: Callable[[], str],
        send_fn: Callable[[str, str], tuple[bool, str]],
        ttl_sec: float = DEFAULT_TTL_SEC,
        queue_cap: int = DEFAULT_QUEUE_CAP,
        poll_interval: float = 2.0,
    ):
        self._db_path_getter = db_path_getter
        self._send_fn = send_fn
        self.ttl_sec = ttl_sec
        self.queue_cap = queue_cap
        self.poll_interval = poll_interval
        self._db_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path_getter(), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        ensure_outbox_schema(conn)
        return conn

    def enqueue(
        self,
        text: str,
        category: str = "info",
        dedup_key: str = "",
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        now: float | None = None,
    ) -> int | None:
        ts = float(now if now is not None else time.time())
        dedup = (dedup_key or "").strip()

        with self._db_lock:
            conn = self._connect()
            try:
                # WAN down + up coalescing: if a wan_down is still pending and wan_up arrives,
                # replace the pending wan_down with a single recovery summary.
                if category == "wan_up":
                    pending_down = conn.execute(
                        "SELECT id, created_at FROM notification_outbox "
                        "WHERE category = 'wan_down' AND status = 'pending' "
                        "ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if pending_down is not None:
                        down_str = datetime.datetime.fromtimestamp(pending_down["created_at"]).strftime("%H:%M:%S")
                        up_str = datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
                        coalesced_text = (
                            f"🟢 <b>Интернет восстановлен</b>\n"
                            f"Интернет отсутствовал с {down_str} до {up_str}, сейчас восстановлен."
                        )
                        conn.execute(
                            "UPDATE notification_outbox "
                            "SET category = 'wan_recovered', dedup_key = 'wan_recovered', "
                            "text = ?, next_attempt_at = ?, last_error = '' "
                            "WHERE id = ?",
                            (coalesced_text, ts, pending_down["id"]),
                        )
                        # Cancel any other stale pending wan_down rows
                        conn.execute(
                            "UPDATE notification_outbox SET status = 'expired' "
                            "WHERE category = 'wan_down' AND status = 'pending' AND id != ?",
                            (pending_down["id"],),
                        )
                        conn.commit()
                        self._wake_event.set()
                        return int(pending_down["id"])

                # Deduplication against still-pending non-expired rows
                if dedup:
                    existing = conn.execute(
                        "SELECT id FROM notification_outbox "
                        "WHERE dedup_key = ? AND status = 'pending' AND created_at >= ? "
                        "LIMIT 1",
                        (dedup, ts - self.ttl_sec),
                    ).fetchone()
                    if existing is not None:
                        return None

                # Enforce queue cap by expiring oldest pending items if full
                pending_count = conn.execute(
                    "SELECT COUNT(*) FROM notification_outbox WHERE status = 'pending'"
                ).fetchone()[0]
                if pending_count >= self.queue_cap:
                    overflow = pending_count - self.queue_cap + 1
                    conn.execute(
                        "UPDATE notification_outbox SET status = 'expired', last_error = 'queue_cap' "
                        "WHERE id IN ("
                        "  SELECT id FROM notification_outbox WHERE status = 'pending' "
                        "  ORDER BY id ASC LIMIT ?"
                        ")",
                        (overflow,),
                    )

                cur = conn.execute(
                    """INSERT INTO notification_outbox
                       (dedup_key, category, text, status, attempts, max_attempts, created_at, next_attempt_at, last_error)
                       VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, '')""",
                    (dedup, category, text, max(1, int(max_attempts)), ts, ts),
                )
                conn.commit()
                row_id = int(cur.lastrowid)
            finally:
                conn.close()

        self._wake_event.set()
        return row_id

    def process_once(self, now: float | None = None, limit: int = 10) -> dict:
        ts = float(now if now is not None else time.time())
        stats = {"sent": 0, "retried": 0, "failed": 0, "expired": 0}

        # Step 1: expire old pending items and fetch due rows
        with self._db_lock:
            conn = self._connect()
            try:
                cur_exp = conn.execute(
                    "UPDATE notification_outbox SET status = 'expired', last_error = 'ttl_expired' "
                    "WHERE status = 'pending' AND created_at < ?",
                    (ts - self.ttl_sec,),
                )
                stats["expired"] = cur_exp.rowcount
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, dedup_key, category, text, attempts, max_attempts, created_at "
                        "FROM notification_outbox "
                        "WHERE status = 'pending' AND next_attempt_at <= ? "
                        "ORDER BY id ASC LIMIT ?",
                        (ts, limit),
                    ).fetchall()
                ]
                conn.commit()
            finally:
                conn.close()

        # Step 2: deliver outside DB lock so HTTP never blocks SQLite
        for row in rows:
            try:
                ok, status_msg = self._send_fn(row["text"], row["category"])
            except Exception as e:
                ok, status_msg = False, f"{type(e).__name__}: {str(e)[:120]}"

            new_attempts = row["attempts"] + 1
            with self._db_lock:
                conn = self._connect()
                try:
                    if ok:
                        conn.execute(
                            "UPDATE notification_outbox SET status = 'sent', attempts = ?, last_error = '' WHERE id = ?",
                            (new_attempts, row["id"]),
                        )
                        stats["sent"] += 1
                    elif new_attempts >= row["max_attempts"]:
                        conn.execute(
                            "UPDATE notification_outbox SET status = 'failed', attempts = ?, last_error = ? WHERE id = ?",
                            (new_attempts, str(status_msg)[:200], row["id"]),
                        )
                        stats["failed"] += 1
                    else:
                        delay = min(BACKOFF_MAX_SEC, BACKOFF_BASE_SEC * (2 ** (new_attempts - 1)))
                        conn.execute(
                            "UPDATE notification_outbox "
                            "SET status = 'pending', attempts = ?, next_attempt_at = ?, last_error = ? "
                            "WHERE id = ?",
                            (new_attempts, ts + delay, str(status_msg)[:200], row["id"]),
                        )
                        stats["retried"] += 1
                    conn.commit()
                finally:
                    conn.close()

        return stats

    def get_stats(self) -> dict:
        with self._db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM notification_outbox GROUP BY status"
                ).fetchall()
                counts = {r["status"]: r["cnt"] for r in rows}
            finally:
                conn.close()
        return {
            "pending": counts.get("pending", 0),
            "sent": counts.get("sent", 0),
            "failed": counts.get("failed", 0),
            "expired": counts.get("expired", 0),
            "worker_alive": bool(self._thread and self._thread.is_alive()),
        }

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()

            def _worker():
                while not self._stop_event.is_set():
                    try:
                        self.process_once()
                    except Exception:
                        logger.exception("Notification outbox worker iteration failed")
                    self._wake_event.wait(self.poll_interval)
                    self._wake_event.clear()

            self._thread = threading.Thread(target=_worker, name="NotificationOutboxWorker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            self._stop_event.set()
            self._wake_event.set()
            t = self._thread
            self._thread = None
        if t and t.is_alive():
            t.join(timeout=timeout)
