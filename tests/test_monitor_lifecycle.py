import threading
import time
import pytest

import monitor


def test_start_monitor_is_idempotent(isolated_env):
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        return []

    monitor.start_monitor(fetch, lambda: "running", interval=5.0, initial_delay=0.05)
    t1 = monitor._monitor_thread
    monitor.start_monitor(fetch, lambda: "running", interval=5.0, initial_delay=0.05)
    t2 = monitor._monitor_thread
    assert t1 is t2
    assert monitor.get_monitor_health()["state"] == "running"
    monitor.stop_monitor()


def test_init_db_failure_allows_retry(isolated_env, monkeypatch):
    real_init = monitor.init_db
    state = {"fail": True}

    def flaky_init(force=False):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("db locked")
        return real_init(force=force)

    monkeypatch.setattr(monitor, "init_db", flaky_init)
    with pytest.raises(RuntimeError):
        monitor.start_monitor(lambda: [], lambda: "running", interval=5.0, initial_delay=0.05)
    assert monitor.get_monitor_health()["state"] == "failed"

    # Subsequent retry must succeed
    monitor.start_monitor(lambda: [], lambda: "running", interval=5.0, initial_delay=0.05)
    assert monitor.get_monitor_health()["state"] == "running"
    monitor.stop_monitor()


def test_stop_monitor_stops_cleanly(isolated_env):
    monitor.start_monitor(lambda: [], lambda: "running", interval=5.0, initial_delay=0.05)
    t = monitor._monitor_thread
    assert t is not None and t.is_alive()
    monitor.stop_monitor(timeout=3.0)
    assert monitor.get_monitor_health()["state"] == "stopped"
    assert monitor.get_monitor_health()["monitor_alive"] is False
    assert not t.is_alive()


def test_monotonic_wait_avoids_drift_and_burst_catchup(isolated_env, monkeypatch):
    waits = []
    done = threading.Event()

    def fake_wait(timeout=None):
        waits.append(timeout)
        if len(waits) >= 2:
            done.set()
            monitor._stop_event.set()
            return True
        return False

    monkeypatch.setattr(monitor._stop_event, "wait", fake_wait)
    # Keep the cycle independent of ICMP/WAN availability in CI and offline hosts.
    monkeypatch.setattr(monitor, "_ping_measure_ms", lambda host: 1.0)
    monkeypatch.setattr(monitor, "_ping_ok", lambda host: True)

    def slow_fetch():
        time.sleep(0.05)
        return []

    monitor.start_monitor(slow_fetch, lambda: "running", interval=10.0, initial_delay=0.0)
    assert done.wait(timeout=3.0)
    monitor.stop_monitor()
    # Wait is clamped to max(1.0, interval - elapsed) and never negative or zero-burst
    assert all(1.0 <= w <= 10.0 for w in waits)


def test_sleep_gap_suppresses_mass_alert_flood(isolated_env, monkeypatch):
    import common
    common.write_json_atomic(
        monitor.NOTIF_FILE,
        {"enabled": True, "bot_token": "123456789:TESTTESTTESTTESTTESTTEST", "chat_id": "1", "alert_unknown_device": True, "log": []},
    )
    enqueued = []
    monkeypatch.setattr(monitor, "enqueue_notification", lambda *a, **k: enqueued.append((a, k)))

    unknown_dev = [{"mac": "aa:bb:cc:dd:ee:99", "name": "Guest", "ip": "192.0.2.99", "online": True, "unknown": True}]
    # With suppress_notifications=True (wake-from-sleep recovery cycle), no alert is enqueued
    monitor.run_monitor_cycle(lambda: unknown_dev, lambda: "running", suppress_notifications=True)
    assert enqueued == []
    h = monitor.get_monitor_health()
    assert h["subsystems"]["devices"]["ok"] is True
    assert h["subsystems"]["sqlite_sync"]["ok"] is True
