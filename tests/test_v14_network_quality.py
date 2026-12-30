"""Release v1.4 B2 tests — Network Quality Report («Качество интернета»)."""
from datetime import datetime, timedelta

import app as app_mod
import monitor


def _hour_key(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:00")


def test_quality_empty_period(isolated_env):
    res = monitor.get_network_quality_series("24h")
    assert res["has_data"] is False
    assert res["summary"]["observed_availability_pct"] is None
    assert res["summary"]["checks_ok"] == 0
    assert res["summary"]["checks_fail"] == 0
    assert len(res["series"]) == 24
    assert all(b["status"] == "unobserved" for b in res["series"])


def test_quality_observed_availability(isolated_env):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hk = _hour_key(now)
    for _ in range(9):
        monitor.record_network_quality(ok=True, ping_ms=10.0, hour_key=hk)
    monitor.record_network_quality(ok=False, hour_key=hk)

    res = monitor.get_network_quality_series("24h")
    assert res["has_data"] is True
    assert res["summary"]["checks_ok"] == 9
    assert res["summary"]["checks_fail"] == 1
    assert res["summary"]["observed_availability_pct"] == 90.0
    assert "наблюд" in res["summary"]["availability_label"].lower()


def test_quality_sleep_gap(isolated_env):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hk = _hour_key(now)
    monitor.record_network_quality(ok=True, hour_key=hk)
    monitor.record_network_quality(unobserved_gap_sec=1800, hour_key=hk)

    res = monitor.get_network_quality_series("24h")
    assert res["summary"]["unobserved_gap_minutes"] == 30.0
    assert res["summary"]["observed_availability_pct"] == 100.0
    assert res["summary"]["outage_count"] == 0


def test_quality_multiple_outages(isolated_env):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hk1 = _hour_key(now - timedelta(hours=2))
    hk2 = _hour_key(now - timedelta(hours=1))
    monitor.record_network_quality(ok=False, outage_duration_sec=45, hour_key=hk1)
    monitor.record_network_quality(ok=False, outage_duration_sec=120, hour_key=hk2)

    res = monitor.get_network_quality_series("24h")
    assert res["summary"]["outage_count"] == 2
    assert res["summary"]["longest_outage_sec"] == 120.0
    outage_buckets = [b for b in res["series"] if b["status"] == "outage"]
    assert len(outage_buckets) == 2


def test_quality_hour_boundaries(isolated_env):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hk_prev = _hour_key(now - timedelta(hours=1))
    hk_curr = _hour_key(now)
    monitor.record_network_quality(ok=True, ping_ms=12.0, hour_key=hk_prev)
    monitor.record_network_quality(ok=False, hour_key=hk_curr)

    res = monitor.get_network_quality_series("24h")
    by_key = {b["hour_key"]: b for b in res["series"]}
    assert by_key[hk_prev]["checks_ok"] == 1
    assert by_key[hk_prev]["checks_fail"] == 0
    assert by_key[hk_curr]["checks_ok"] == 0
    assert by_key[hk_curr]["checks_fail"] == 1


def test_quality_ping_weighted_average(isolated_env):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hk1 = _hour_key(now - timedelta(hours=1))
    hk2 = _hour_key(now)
    for _ in range(3):
        monitor.record_network_quality(ok=True, ping_ms=10.0, hour_key=hk1)
    monitor.record_network_quality(ok=True, ping_ms=50.0, hour_key=hk2)

    res = monitor.get_network_quality_series("24h")
    assert res["summary"]["ping_samples"] == 4
    assert res["summary"]["avg_ping_ms"] == 20.0


def test_quality_series_contract(auth_client):
    client, _ = auth_client
    for rng, expected_len in [("24h", 24), ("7d", 168), ("30d", 720)]:
        r = client.get(f"/api/reports/network/series?range={rng}")
        assert r.status_code == 200
        d = r.get_json()
        assert d["ok"] is True
        assert d["range"] == rng
        assert len(d["series"]) == expected_len
        assert len(d["heatmap"]) == 7
        assert all(len(day["cells"]) == 24 for day in d["heatmap"])
        assert "recent_incidents" in d and "generated_at" in d


def test_quality_no_additional_router_calls(auth_client, monkeypatch):
    client, _ = auth_client
    calls = []
    monkeypatch.setattr(app_mod.router, "exec_cmd", lambda *a, **k: calls.append(a))
    r = client.get("/api/reports/network/series?range=7d")
    assert r.status_code == 200
    assert calls == []
