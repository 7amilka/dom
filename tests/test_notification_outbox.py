import sqlite3

from services.notifications import NotificationOutbox


def _count_by_status(db_path: str) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute("SELECT status, COUNT(*) FROM notification_outbox GROUP BY status").fetchall())
    finally:
        conn.close()


def test_deferred_delivery_retries_and_succeeds(isolated_env):
    db = isolated_env["db_file"]
    attempts = {"n": 0}

    def flaky_send(text, category="info"):
        attempts["n"] += 1
        if attempts["n"] < 2:
            return False, "temporary 503"
        return True, "Доставлено"

    ob = NotificationOutbox(lambda: db, flaky_send)
    t0 = 1_700_000_000.0
    ob.enqueue("hello", category="info", now=t0)

    s1 = ob.process_once(now=t0)
    assert s1["retried"] == 1
    assert _count_by_status(db).get("pending") == 1

    # Advance past backoff window -> delivered
    s2 = ob.process_once(now=t0 + 10.0)
    assert s2["sent"] == 1
    assert _count_by_status(db).get("sent") == 1


def test_restart_recovery_delivers_persisted_pending_items(isolated_env):
    db = isolated_env["db_file"]
    t0 = 1_700_000_000.0

    # Instance 1 enqueues and exits before sending
    ob1 = NotificationOutbox(lambda: db, lambda txt, cat="info": (False, "offline"))
    ob1.enqueue("persisted alert", category="podkop_down", dedup_key="podkop_down", now=t0)

    # Instance 2 (simulating panel restart) picks it up from SQLite and delivers
    delivered = []
    ob2 = NotificationOutbox(lambda: db, lambda txt, cat="info": (delivered.append(txt) or True, "ok"))
    s = ob2.process_once(now=t0 + 1.0)
    assert s["sent"] == 1
    assert delivered == ["persisted alert"]


def test_deduplication_skips_duplicate_pending_key(isolated_env):
    db = isolated_env["db_file"]
    t0 = 1_700_000_000.0
    ob = NotificationOutbox(lambda: db, lambda txt, cat="info": (True, "ok"))

    id1 = ob.enqueue("unknown dev", category="unknown_device", dedup_key="unk:aa:bb", now=t0)
    id2 = ob.enqueue("unknown dev", category="unknown_device", dedup_key="unk:aa:bb", now=t0 + 5.0)
    assert id1 is not None
    assert id2 is None
    assert _count_by_status(db).get("pending") == 1


def test_wan_down_and_up_coalescing(isolated_env):
    db = isolated_env["db_file"]
    t0 = 1_700_000_000.0
    sent_texts = []
    ob = NotificationOutbox(lambda: db, lambda txt, cat="info": (sent_texts.append((cat, txt)) or True, "ok"))

    ob.enqueue("WAN down", category="wan_down", dedup_key="wan_down", now=t0)
    ob.enqueue("WAN up", category="wan_up", dedup_key="wan_up", now=t0 + 120.0)

    s = ob.process_once(now=t0 + 125.0)
    assert s["sent"] == 1
    assert len(sent_texts) == 1
    cat, txt = sent_texts[0]
    assert cat == "wan_recovered"
    assert "Интернет отсутствовал с" in txt
    assert "сейчас восстановлен" in txt


def test_expiry_and_max_attempts(isolated_env):
    db = isolated_env["db_file"]
    t0 = 1_700_000_000.0
    ob = NotificationOutbox(lambda: db, lambda txt, cat="info": (False, "500"), ttl_sec=60.0)

    # Item 1 hits max_attempts=2 -> failed
    ob.enqueue("fail me", category="info", max_attempts=2, now=t0)
    ob.process_once(now=t0)
    ob.process_once(now=t0 + 10.0)
    assert _count_by_status(db).get("failed") == 1

    # Item 2 expires past TTL -> expired
    ob.enqueue("expire me", category="info", max_attempts=5, now=t0)
    s = ob.process_once(now=t0 + 120.0)
    assert s["expired"] == 1
    assert _count_by_status(db).get("expired") == 1
