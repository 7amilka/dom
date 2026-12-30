"""Stage A (Release v1.3.1) reliability & concurrency regression tests (A1-A8)."""

import io
import pathlib
import sqlite3
import tarfile
import threading

import app as app_mod
import monitor
import tv_control
from services import backup_store, scenarios
from services.notifications import NotificationOutbox
from services.snapshots import SnapshotManager


# ---------------- A1: Outbox delivery race & stale recovery ----------------

def test_outbox_wan_recovery_not_lost(tmp_path):
    """Reproduce exact T1-T7 race: wan_up arrives while wan_down is currently 'sending'."""
    db_path = str(tmp_path / "outbox.db")
    send_started = threading.Event()
    allow_finish = threading.Event()
    sent_items: list[tuple[str, str]] = []

    def fake_send(text: str, category: str):
        sent_items.append((category, text))
        if category == "wan_down":
            send_started.set()
            assert allow_finish.wait(timeout=5.0)
        return True, "ok"

    outbox = NotificationOutbox(lambda: db_path, fake_send)
    # T1: enqueue wan_down
    outbox.enqueue("WAN down", category="wan_down", dedup_key="wan_down", now=1000.0)

    # T2-T3: worker thread starts sending wan_down
    t = threading.Thread(target=lambda: outbox.process_once(now=1001.0))
    t.start()
    assert send_started.wait(timeout=5.0)

    # T4-T5: WAN recovers while wan_down is in 'sending'
    rec_id = outbox.enqueue("WAN up", category="wan_up", dedup_key="wan_up", now=1002.0)
    assert rec_id is not None

    # T6-T7: wan_down finishes sending
    allow_finish.set()
    t.join(timeout=5.0)

    # Process again — the new wan_recovered row MUST still be delivered!
    stats2 = outbox.process_once(now=1003.0)
    assert stats2["sent"] == 1
    cats = [c for c, _ in sent_items]
    assert cats == ["wan_down", "wan_recovered"]

    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT category, status FROM notification_outbox ORDER BY id ASC").fetchall()
    conn.close()
    assert rows == [("wan_down", "sent"), ("wan_recovered", "sent")]


def test_outbox_stale_sending_recovery_and_retention(tmp_path):
    db_path = str(tmp_path / "outbox_stale.db")
    delivered: list[str] = []
    outbox = NotificationOutbox(
        lambda: db_path,
        lambda text, cat: (delivered.append(cat) or True, "ok"),
        sending_lease_sec=60.0,
    )
    row_id = outbox.enqueue("Alert", category="info", dedup_key="k1", now=1000.0)

    # Simulate crash while row was in 'sending' at t=1000
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE notification_outbox SET status='sending', claimed_at=1000.0, claim_token='old' WHERE id=?", (row_id,))
    # Also insert an old sent row (20 days ago) for retention cleanup check
    conn.execute(
        "INSERT INTO notification_outbox (dedup_key, category, text, status, attempts, max_attempts, created_at, next_attempt_at, last_error, claimed_at, claim_token) "
        "VALUES ('old', 'info', 'old', 'sent', 1, 5, ?, ?, '', 0, '')",
        (1000.0 - 20 * 86400, 1000.0 - 20 * 86400),
    )
    conn.commit()
    conn.close()

    # After lease expires (t=1100 > 1000 + 60), process_once recovers and sends it
    stats = outbox.process_once(now=1100.0)
    assert stats["recovered"] == 1
    assert stats["sent"] == 1
    assert delivered == ["info"]

    conn2 = sqlite3.connect(db_path)
    remaining = conn2.execute("SELECT COUNT(*) FROM notification_outbox WHERE dedup_key = 'old'").fetchone()[0]
    conn2.close()
    assert remaining == 0


# ---------------- A2: Unified device observation path ----------------

def test_ui_does_not_consume_first_device_event(monkeypatch):
    """Opening UI before monitor cycle must still record the device system_event once, without duplicates."""
    monitor.init_db(force=True)
    fake_dev = {
        "mac": "aa:bb:cc:dd:ee:99",
        "ip": "10.20.30.99",
        "name": "guest-phone",
        "lan_domain": "guest-phone.lan",
        "online": True,
        "band": "5 ГГц",
        "signal": -55,
        "snr": 35,
        "state": "REACHABLE",
        "is_static": False,
        "unknown": True,
        "section": "",
    }
    monkeypatch.setattr(app_mod, "_fetch_devices_raw", lambda: [dict(fake_dev)])
    app_mod._invalidate_devices_cache()

    # 1. UI fetches devices first
    devs, _ = app_mod._fetch_devices_with_meta()
    assert len(devs) == 1

    # System event for the new device MUST already be recorded
    evs = monitor.get_system_events(category="device", limit=20)
    assert len(evs) == 1
    assert evs[0]["device_mac"] == "aa:bb:cc:dd:ee:99"

    # 2. Subsequent monitor cycle runs with the same device -> must NOT create a duplicate event
    monkeypatch.setattr(monitor, "_ping_ok", lambda host: True)
    monitor.run_monitor_cycle(lambda: [dict(fake_dev)], lambda: "running", suppress_notifications=True)
    evs_after = monitor.get_system_events(category="device", limit=20)
    assert len(evs_after) == 1


# ---------------- A3: Backup v2 manifest completeness ----------------

def test_backup_incomplete_without_manifest(tmp_path):
    """A v2 backup archive with valid .tar.gz and .sha256 but missing .meta.json must be incomplete & not downloadable."""
    fname = backup_store.generate_backup_name()
    tar_path = tmp_path / fname
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"config system"
        info = tarfile.TarInfo(name="etc/config/system")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    tar_path.write_bytes(buf.getvalue())

    sha = backup_store._sha256_file(tar_path)
    (tmp_path / f"{fname}.sha256").write_text(f"{sha}  {fname}\n", encoding="utf-8")

    # Missing .meta.json -> incomplete, downloadable=False, file NOT deleted
    insp = backup_store.inspect_backup(tar_path)
    assert insp["status"] == "incomplete"
    assert insp["downloadable"] is False
    assert tar_path.is_file()

    # Legacy v1 archive without .meta.json still works as legacy
    v1_name = "ax3000t-config-2026-12-30_15-00.tar.gz"
    v1_path = tmp_path / v1_name
    v1_path.write_bytes(buf.getvalue())
    v1_insp = backup_store.inspect_backup(v1_path)
    assert v1_insp["status"] == "legacy"
    assert v1_insp["downloadable"] is True


# ---------------- A4: Monitor lifecycle state machine & stats collector shutdown ----------------

def test_simultaneous_monitor_start(monkeypatch):
    monitor.stop_monitor(timeout=3.0)
    entered = threading.Event()
    release = threading.Event()
    orig_init = monitor.init_db
    init_calls = []

    def slow_init():
        init_calls.append(1)
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_init()

    monkeypatch.setattr(monitor, "init_db", slow_init)
    try:
        t1 = threading.Thread(target=lambda: monitor.start_monitor(lambda: [], lambda: "running", interval=60.0, initial_delay=60.0))
        t1.start()
        assert entered.wait(timeout=5.0)

        # Second concurrent start while first is in STARTING must be a no-op
        t2 = threading.Thread(target=lambda: monitor.start_monitor(lambda: [], lambda: "running", interval=60.0, initial_delay=60.0))
        t2.start()
        t2.join(timeout=5.0)

        release.set()
        t1.join(timeout=5.0)

        mon_threads = [th for th in threading.enumerate() if th.name == "HomeAdminMonitor" and th.is_alive()]
        assert len(mon_threads) == 1
        assert len(init_calls) == 1
    finally:
        release.set()
        monitor.stop_monitor(timeout=3.0)


def test_stop_during_start(monkeypatch):
    monitor.stop_monitor(timeout=3.0)
    entered = threading.Event()
    release = threading.Event()
    orig_init = monitor.init_db

    def slow_init():
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_init()

    monkeypatch.setattr(monitor, "init_db", slow_init)
    try:
        t1 = threading.Thread(target=lambda: monitor.start_monitor(lambda: [], lambda: "running", interval=60.0, initial_delay=60.0))
        t1.start()
        assert entered.wait(timeout=5.0)

        # Stop requested while start_monitor is still initializing
        monitor.stop_monitor(timeout=2.0)
        release.set()
        t1.join(timeout=5.0)

        mon_threads = [th for th in threading.enumerate() if th.name == "HomeAdminMonitor" and th.is_alive()]
        assert len(mon_threads) == 0
        assert monitor.get_monitor_health()["state"] == "stopped"
    finally:
        release.set()
        monitor.stop_monitor(timeout=3.0)


def test_stats_collector_shutdown(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(app_mod, "_collect_router_stats_sample", lambda: called.set())
    app_mod.stop_stats_collector(timeout=3.0)
    app_mod._start_stats_collector(interval=30.0)
    try:
        assert called.wait(timeout=5.0)
        assert app_mod.stop_stats_collector(timeout=5.0) is True
        stats_threads = [th for th in threading.enumerate() if th.name == "RouterStatsCollector" and th.is_alive()]
        assert len(stats_threads) == 0
    finally:
        app_mod.stop_stats_collector(timeout=3.0)


# ---------------- A5: SnapshotManager generation invalidation ----------------

def test_snapshot_invalidate_during_refresh():
    sm = SnapshotManager(ttls={"devices": 60.0})
    fetch_started = threading.Event()
    allow_finish = threading.Event()

    def old_fetcher():
        fetch_started.set()
        assert allow_finish.wait(timeout=5.0)
        return {"v": "old"}

    res_box = {}
    t = threading.Thread(target=lambda: res_box.update({"r": sm.get("devices", old_fetcher)}))
    t.start()
    assert fetch_started.wait(timeout=5.0)

    # Invalidate while old_fetcher is still running
    sm.invalidate("devices")
    allow_finish.set()
    t.join(timeout=5.0)

    # Next get() MUST NOT see stale 'old' from cache; it must call new_fetcher!
    data, meta = sm.get("devices", lambda: {"v": "new"})
    assert data == {"v": "new"}
    assert meta["stale"] is False


# ---------------- A6: TV command queue expired before start ----------------

def test_expired_tv_command_not_started():
    q = tv_control._TVCommandQueue("test-tv", max_pending=5, default_timeout=5.0)
    first_started = threading.Event()
    release_first = threading.Event()
    second_calls: list[int] = []

    try:
        t1 = threading.Thread(
            target=lambda: q.submit(
                lambda: (first_started.set(), release_first.wait(timeout=5.0), (True, {"ok": True}))[2],
                timeout=5.0,
            )
        )
        t1.start()
        assert first_started.wait(timeout=5.0)

        # Submit second command with very short timeout while first is blocking the worker
        ok, payload = q.submit(lambda: (second_calls.append(1), (True, {"ok": True}))[1], timeout=0.05)
        assert ok is False
        assert payload.get("state") == "expired_before_start"

        # Release first command and wait for worker to drain queue
        release_first.set()
        t1.join(timeout=5.0)
        assert q.shutdown(timeout=5.0) is True

        # Second command MUST NEVER have been executed!
        assert second_calls == []
    finally:
        release_first.set()
        q.shutdown(timeout=3.0)


# ---------------- A7: Scenario step timeout -> result_unknown + stops dependents ----------------

def test_step_timeout_must_distinguish_unknown():
    monitor.init_db(force=True)
    sc = scenarios.save_scenario({
        "name": "Test Unknown Timeout",
        "steps": [
            {"action": "diag_internet", "params": {}, "timeout_sec": 0.1},
            {"action": "podkop_check", "params": {}, "timeout_sec": 5.0},
        ],
    })
    step1_started = threading.Event()
    release_step1 = threading.Event()
    step2_called: list[int] = []

    def slow_step1(params):
        step1_started.set()
        release_step1.wait(timeout=5.0)
        return True, "late done"

    def step2(params):
        step2_called.append(1)
        return True, "should not run"

    try:
        run = scenarios.run_scenario(
            sc["id"],
            executors={"diag_internet": slow_step1, "podkop_check": step2},
            async_run=False,
        )
        assert run["status"] == "error"
        assert run["steps_status"][0]["outcome"] == "result_unknown"
        assert run["steps_status"][0]["result_unknown"] is True
        assert "result_unknown" in run["steps_status"][0]["message"]
        assert run["steps_status"][1]["status"] == "pending"
        assert step2_called == []
    finally:
        release_step1.set()


# ---------------- A8 + A3 Frontend contracts ----------------

def test_poll_manager_error_propagation_and_backup_ui_contract():
    root = pathlib.Path(__file__).resolve().parent.parent
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    html = (root / "templates" / "index.html").read_text(encoding="utf-8")

    # A8: visibilitychange aborts inflight, stale finally checks p identity, initial loads use pollManager.run
    assert "this.abortAll();" in js
    assert "if (this._inflight.get(key) === p) this._inflight.delete(key);" in js
    assert 'pollManager.run("router_stats"' in js
    assert 'pollManager.run("ping"' in js
    assert 'pollManager.run("topology"' in js
    assert "if (signal) throw e;" in js

    # A3 UI: backup status badges, downloadable check, passport verify button, zero onclick=
    assert "BACKUP_STATUS_META" in js
    assert "verifyBackupPassport" in js
    assert 'act === "verify-backup"' in js
    assert "b.downloadable !== false" in js
    assert "onclick=" not in html
    assert "app.js?v=" in html
