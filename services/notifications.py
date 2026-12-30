"""SQLite-backed Telegram notification outbox with atomic claim, retry, dedup, and WAN coalescing."""

from __future__ import annotations

import datetime
import logging
import sqlite3
import threading
import time
import uuid
from typing import Callable

logger = logging.getLogger("home_admin.notifications")

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TTL_SEC = 3600.0
DEFAULT_QUEUE_CAP = 100
BACKOFF_BASE_SEC = 5.0
BACKOFF_MAX_SEC = 300.0
DEFAULT_SENDING_LEASE_SEC = 120.0

RETENTION_SENT_SEC = 14 * 86400.0
RETENTION_FAILED_SEC = 30 * 86400.0
RETENTION_EXPIRED_SEC = 7 * 86400.0
CLEANUP_INTERVAL_SEC = 300.0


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
            last_error TEXT NOT NULL DEFAULT '',
            claimed_at REAL NOT NULL DEFAULT 0,
            claim_token TEXT NOT NULL DEFAULT ''
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(notification_outbox)").fetchall()}
    if "claimed_at" not in cols:
        conn.execute("ALTER TABLE notification_outbox ADD COLUMN claimed_at REAL NOT NULL DEFAULT 0")
    if "claim_token" not in cols:
        conn.execute("ALTER TABLE notification_outbox ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_status_next ON notification_outbox (status, next_attempt_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_dedup_status ON notification_outbox (dedup_key, status)"
    )


class NotificationOutbox:
    """Durable SQLite outbox with atomic claim (pending -> sending -> sent/retry/failed/expired)."""

    def __init__(
        self,
        db_path_getter: Callable[[], str],
        send_fn: Callable[[str, str], tuple[bool, str]],
        ttl_sec: float = DEFAULT_TTL_SEC,
        queue_cap: int = DEFAULT_QUEUE_CAP,
        poll_interval: float = 2.0,
        sending_lease_sec: float = DEFAULT_SENDING_LEASE_SEC,
    ):
        self._db_path_getter = db_path_getter
        self._send_fn = send_fn
        self.ttl_sec = ttl_sec
        self.queue_cap = queue_cap
        self.poll_interval = poll_interval
        self.sending_lease_sec = sending_lease_sec
        self._db_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cleanup_ts: float = 0.0

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path_getter(), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        ensure_outbox_schema(conn)
        return conn

    def _recover_stale_sending_locked(self, conn: sqlite3.Connection, ts: float) -> int:
        cutoff = ts - self.sending_lease_sec
        cur = conn.execute(
            "UPDATE notification_outbox "
            "SET status = 'pending', claimed_at = 0, claim_token = '', last_error = 'stale_sending_recovered' "
            "WHERE status = 'sending' AND claimed_at < ?",
            (cutoff,),
        )
        return int(cur.rowcount or 0)

    def cleanup_old_rows(self, now: float | None = None, batch_limit: int = 500) -> int:
        """Bounded retention cleanup for old terminal rows (no VACUUM)."""
        ts = float(now if now is not None else time.time())
        deleted = 0
        with self._db_lock:
            conn = self._connect()
            try:
                for st, max_age in (
                    ("sent", RETENTION_SENT_SEC),
                    ("failed", RETENTION_FAILED_SEC),
                    ("expired", RETENTION_EXPIRED_SEC),
                ):
                    cur = conn.execute(
                        "DELETE FROM notification_outbox WHERE id IN ("
                        "  SELECT id FROM notification_outbox WHERE status = ? AND created_at < ? "
                        "  ORDER BY id ASC LIMIT ?"
                        ")",
                        (st, ts - max_age, batch_limit),
                    )
                    deleted += int(cur.rowcount or 0)
                conn.commit()
                self._last_cleanup_ts = ts
            finally:
                conn.close()
        return deleted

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
                # WAN down + up coalescing: ONLY mutate a wan_down row that is still 'pending'.
                # NEVER mutate a row already in 'sending' — if wan_down is currently 'sending',
                # insert a NEW pending row for wan_recovered so recovery is never lost.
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
                        cur_upd = conn.execute(
                            "UPDATE notification_outbox "
                            "SET category = 'wan_recovered', dedup_key = 'wan_recovered', "
                            "text = ?, next_attempt_at = ?, last_error = '' "
                            "WHERE id = ? AND status = 'pending'",
                            (coalesced_text, ts, pending_down["id"]),
                        )
                        if cur_upd.rowcount == 1:
                            conn.execute(
                                "UPDATE notification_outbox SET status = 'expired' "
                                "WHERE category = 'wan_down' AND status = 'pending' AND id != ?",
                                (pending_down["id"],),
                            )
                            conn.commit()
                            self._wake_event.set()
                            return int(pending_down["id"])
                    else:
                        sending_down = conn.execute(
                            "SELECT id, created_at FROM notification_outbox "
                            "WHERE category = 'wan_down' AND status = 'sending' "
                            "ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                        if sending_down is not None:
                            category = "wan_recovered"
                            dedup = "wan_recovered"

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
                       (dedup_key, category, text, status, attempts, max_attempts, created_at, next_attempt_at, last_error, claimed_at, claim_token)
                       VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, '', 0, '')""",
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
        stats = {"sent": 0, "retried": 0, "failed": 0, "expired": 0, "recovered": 0}

        # Step 1: recover stale sending, expire old pending, and atomically claim due pending rows
        claimed_rows: list[dict] = []
        claim_token = uuid.uuid4().hex
        with self._db_lock:
            conn = self._connect()
            try:
                stats["recovered"] = self._recover_stale_sending_locked(conn, ts)
                cur_exp = conn.execute(
                    "UPDATE notification_outbox SET status = 'expired', last_error = 'ttl_expired' "
                    "WHERE status = 'pending' AND created_at < ?",
                    (ts - self.ttl_sec,),
                )
                stats["expired"] = int(cur_exp.rowcount or 0)
                candidates = conn.execute(
                    "SELECT id, dedup_key, category, text, attempts, max_attempts, created_at "
                    "FROM notification_outbox "
                    "WHERE status = 'pending' AND next_attempt_at <= ? "
                    "ORDER BY id ASC LIMIT ?",
                    (ts, limit),
                ).fetchall()
                for cand in candidates:
                    cur_claim = conn.execute(
                        "UPDATE notification_outbox "
                        "SET status = 'sending', claimed_at = ?, claim_token = ? "
                        "WHERE id = ? AND status = 'pending'",
                        (ts, claim_token, cand["id"]),
                    )
                    if cur_claim.rowcount == 1:
                        row_dict = dict(cand)
                        row_dict["claim_token"] = claim_token
                        claimed_rows.append(row_dict)
                conn.commit()
            finally:
                conn.close()

        # Step 2: deliver outside DB lock so HTTP never blocks SQLite
        for row in claimed_rows:
            try:
                ok, status_msg = self._send_fn(row["text"], row["category"])
            except Exception as e:
                ok, status_msg = False, f"{type(e).__name__}: {str(e)[:120]}"

            new_attempts = row["attempts"] + 1
            with self._db_lock:
                conn = self._connect()
                try:
                    if ok:
                        cur_fin = conn.execute(
                            "UPDATE notification_outbox "
                            "SET status = 'sent', attempts = ?, last_error = '', claimed_at = 0, claim_token = '' "
                            "WHERE id = ? AND status = 'sending' AND claim_token = ?",
                            (new_attempts, row["id"], row["claim_token"]),
                        )
                        if cur_fin.rowcount == 1:
                            stats["sent"] += 1
                    elif new_attempts >= row["max_attempts"]:
                        cur_fin = conn.execute(
                            "UPDATE notification_outbox "
                            "SET status = 'failed', attempts = ?, last_error = ?, claimed_at = 0, claim_token = '' "
                            "WHERE id = ? AND status = 'sending' AND claim_token = ?",
                            (new_attempts, str(status_msg)[:200], row["id"], row["claim_token"]),
                        )
                        if cur_fin.rowcount == 1:
                            stats["failed"] += 1
                    else:
                        delay = min(BACKOFF_MAX_SEC, BACKOFF_BASE_SEC * (2 ** (new_attempts - 1)))
                        cur_fin = conn.execute(
                            "UPDATE notification_outbox "
                            "SET status = 'pending', attempts = ?, next_attempt_at = ?, last_error = ?, claimed_at = 0, claim_token = '' "
                            "WHERE id = ? AND status = 'sending' AND claim_token = ?",
                            (new_attempts, ts + delay, str(status_msg)[:200], row["id"], row["claim_token"]),
                        )
                        if cur_fin.rowcount == 1:
                            stats["retried"] += 1
                    conn.commit()
                finally:
                    conn.close()

        # Periodic bounded retention cleanup
        if ts - self._last_cleanup_ts >= CLEANUP_INTERVAL_SEC:
            try:
                self.cleanup_old_rows(now=ts)
            except Exception:
                logger.warning("Outbox cleanup_old_rows failed", exc_info=True)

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
            "sending": counts.get("sending", 0),
            "sent": counts.get("sent", 0),
            "failed": counts.get("failed", 0),
            "expired": counts.get("expired", 0),
            "worker_alive": bool(self._thread and self._thread.is_alive()),
        }

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event = threading.Event()
            self._wake_event = threading.Event()
            stop_evt = self._stop_event
            wake_evt = self._wake_event

            # Recover any stale 'sending' rows left from an unclean shutdown
            try:
                with self._db_lock:
                    conn = self._connect()
                    try:
                        self._recover_stale_sending_locked(conn, time.time())
                        conn.commit()
                    finally:
                        conn.close()
            except Exception:
                pass

            def _worker():
                while not stop_evt.is_set():
                    try:
                        self.process_once()
                    except Exception:
                        logger.exception("Notification outbox worker iteration failed")
                    wake_evt.wait(self.poll_interval)
                    wake_evt.clear()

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
