import threading
import time

from services.snapshots import SnapshotManager


def test_concurrent_requests_coalesce_to_single_fetch():
    sm = SnapshotManager(ttls={"devices": 30.0})
    calls = {"n": 0}
    gate = threading.Event()

    def slow_fetch():
        calls["n"] += 1
        gate.wait(timeout=1.0)
        return {"count": calls["n"]}

    results = []
    errors = []

    def worker():
        try:
            results.append(sm.get("devices", slow_fetch))
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    time.sleep(0.05)
    gate.set()
    for t in threads:
        t.join(timeout=3.0)

    assert not errors
    assert calls["n"] == 1
    assert len(results) == 3
    assert all(r[0]["count"] == 1 and r[1]["stale"] is False for r in results)


def test_ttl_expiry_triggers_refresh():
    clock = {"t": 100.0}
    sm = SnapshotManager(ttls={"router_stats": 5.0}, time_fn=lambda: clock["t"])
    seq = {"n": 0}

    def fetch():
        seq["n"] += 1
        return {"v": seq["n"]}

    d1, m1 = sm.get("router_stats", fetch)
    assert d1["v"] == 1 and m1["stale"] is False

    clock["t"] = 103.0
    d2, m2 = sm.get("router_stats", fetch)
    assert d2["v"] == 1 and m2["snapshot_age_seconds"] == 3.0

    clock["t"] = 106.0
    d3, m3 = sm.get("router_stats", fetch)
    assert d3["v"] == 2 and m3["snapshot_age_seconds"] == 0.0


def test_error_falls_back_to_stale_cache():
    clock = {"t": 100.0}
    sm = SnapshotManager(ttls={"services": 10.0}, time_fn=lambda: clock["t"])
    d1, _ = sm.get("services", lambda: [{"id": "router", "online": True}])
    assert d1[0]["online"] is True

    clock["t"] = 120.0
    d2, m2 = sm.get("services", lambda: (_ for _ in ()).throw(RuntimeError("ssh down")))
    assert d2[0]["online"] is True
    assert m2["stale"] is True
    assert m2["snapshot_age_seconds"] == 20.0


def test_recovery_clears_stale_flag():
    clock = {"t": 100.0}
    sm = SnapshotManager(ttls={"devices": 5.0}, time_fn=lambda: clock["t"])
    sm.get("devices", lambda: [{"mac": "02:00:00:00:00:01"}])

    clock["t"] = 110.0
    _, m_stale = sm.get("devices", lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    assert m_stale["stale"] is True

    clock["t"] = 116.0
    d_fresh, m_fresh = sm.get("devices", lambda: [{"mac": "02:00:00:00:00:02"}])
    assert m_fresh["stale"] is False
    assert d_fresh[0]["mac"] == "02:00:00:00:00:02"
