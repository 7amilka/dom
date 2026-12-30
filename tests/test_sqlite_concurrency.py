import io
import sqlite3
import tarfile
import threading
import time

import monitor
from services import backup_store


def test_parallel_thread_reads_and_writes_under_wal(isolated_env):
    errors = []

    def writer(idx):
        try:
            for j in range(10):
                monitor.record_system_event(
                    category="test",
                    title=f"ev-{idx}-{j}",
                    details="concurrent write",
                )
        except Exception as e:
            errors.append(e)

    def reader():
        try:
            for _ in range(15):
                monitor.get_system_events(limit=20)
                monitor.get_network_quality_report()
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=writer, args=(0,)),
        threading.Thread(target=writer, args=(1,)),
        threading.Thread(target=reader),
        threading.Thread(target=reader),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    evs = monitor.get_system_events(category="test", limit=50)
    assert len(evs) == 20


def test_sqlite_busy_timeout_handles_short_write_lock(isolated_env):
    db = isolated_env["db_file"]
    locked = threading.Event()

    def hold_short_lock():
        conn = sqlite3.connect(db, timeout=5)
        try:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.2)
            conn.rollback()
        finally:
            conn.close()

    t = threading.Thread(target=hold_short_lock)
    t.start()
    assert locked.wait(timeout=2.0)
    try:
        ev_id = monitor.record_system_event("busy_test", "waited cleanly")
        assert ev_id > 0
    finally:
        t.join(timeout=3.0)


def test_idempotent_migration_3_to_4_preserves_existing_rows(isolated_env):
    db = isolated_env["db_file"]
    # Build a v3-style DB without v4 columns/tables
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TABLE IF EXISTS system_events")
        conn.execute("DROP TABLE IF EXISTS network_quality_hourly")
        conn.execute("DROP TABLE IF EXISTS devices_history")
        conn.execute("""
            CREATE TABLE devices_history (
                mac TEXT PRIMARY KEY,
                name TEXT,
                last_ip TEXT,
                vendor TEXT,
                is_private INTEGER DEFAULT 0,
                first_seen TEXT,
                last_seen TEXT,
                online_count INTEGER DEFAULT 0,
                last_online INTEGER DEFAULT 0,
                known INTEGER DEFAULT 0,
                note TEXT DEFAULT '',
                icon TEXT DEFAULT ''
            )
        """)
        conn.execute(
            "INSERT INTO devices_history (mac, name, last_ip, known) VALUES ('02:00:00:00:00:aa', 'KeepMe', '192.0.2.5', 1)"
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    finally:
        conn.close()

    # Run init_db twice to verify idempotency
    monitor.init_db(force=True)
    monitor.init_db(force=True)

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 4
        cols = {r[1] for r in conn.execute("PRAGMA table_info(devices_history)").fetchall()}
        assert {"room", "pos_x", "pos_y", "pinned"}.issubset(cols)
        row = conn.execute("SELECT name, known FROM devices_history WHERE mac='02:00:00:00:00:aa'").fetchone()
        assert row == ("KeepMe", 1)
    finally:
        conn.close()


def test_events_quality_report_internet_diag_and_backup_passport(auth_client, isolated_env):
    client, csrf = auth_client

    # Record quality + events + room metadata
    monitor.record_network_quality(ok=True, ping_ms=12.5)
    monitor.record_network_quality(ok=True, ping_ms=17.5)
    monitor.record_network_quality(ok=False)
    monitor.record_network_quality(unobserved_gap_sec=300.0)
    monitor.record_system_event("wan", "WAN down", "test", severity="error")

    rm = client.post(
        "/api/devices/meta",
        json={"mac": "02:00:00:00:00:bb", "room": "Гостиная", "pos_x": 120, "pos_y": -45, "pinned": True},
        headers={"X-CSRF-Token": csrf},
    )
    assert rm.status_code == 200
    meta = rm.get_json()["meta"]
    assert meta["room"] == "Гостиная" and meta["pos_x"] == 120.0 and meta["pinned"] == 1

    re_resp = client.get("/api/events?category=wan")
    assert re_resp.status_code == 200
    assert re_resp.get_json()["count"] >= 1

    rq = client.get("/api/reports/network")
    assert rq.status_code == 200
    q24 = rq.get_json()["last_24h"]
    assert q24["checks_ok"] == 2 and q24["checks_fail"] == 1
    assert q24["unobserved_gap_min"] == 5.0
    assert q24["avg_ping_ms"] == 15.0

    rd = client.get("/api/diag/internet")
    assert rd.status_code == 200
    diag = rd.get_json()
    assert diag["probed"] is False
    assert set(diag["layers"].keys()) == {"lan", "router", "wan", "dns", "podkop"}
    assert diag["probable_cause"]

    # Backup passport verification endpoint
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="etc/config/network")
        payload = b"config interface lan\n"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    pub = backup_store.publish_backup(isolated_env["backups_dir"], buf.getvalue())
    rv = client.get(f"/api/backups/verify/{pub['filename']}")
    assert rv.status_code == 200
    vdata = rv.get_json()
    assert vdata["ok"] is True
    assert vdata["passport"]["format_version"] == 2
    assert "живое восстановление" in vdata["passport"]["verification_note"]
