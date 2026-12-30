from unittest.mock import patch
import app as app_mod
import tv_control


def _fake_router_stats_output(cpu_user=100, cpu_idle=400, wan_rx=10240, wan_tx=20480):
    return (
        f"cpu  {cpu_user} 0 0 {cpu_idle} 0 0 0 0\n"
        "===MEM===\n"
        "MemTotal:       262144 kB\n"
        "MemAvailable:   131072 kB\n"
        "===DF===\n"
        "/dev/ubi0_1 40 10 30 25% /overlay\n"
        "===UP===\n"
        "3660.0 0.0\n"
        "===LOAD===\n"
        "0.10 0.15 0.20 1/50 123\n"
        "===NET===\n"
        f"  wan: {wan_rx} 10 0 0 0 0 0 0 {wan_tx} 10 0 0 0 0 0 0\n"
        "  br-lan: 1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\n"
    )


def test_router_stats_and_reboot_counter_reset(auth_client):
    client, _ = auth_client
    with patch.object(app_mod.router, "exec_cmd", return_value=(_fake_router_stats_output(100, 400, 50000, 60000), "", 0)):
        r1 = client.get("/api/router/stats")
        assert r1.status_code == 200
        d1 = r1.get_json()
        assert d1["mem_total_mb"] == 256.0
        assert "wan_rx_kib_s" in d1
        assert "wan_rx_kbps" in d1

    # Simulate router reboot where counters drop below previous values -> delta must be 0, never negative
    with patch.object(app_mod.router, "exec_cmd", return_value=(_fake_router_stats_output(10, 40, 100, 200), "", 0)):
        s2 = app_mod._collect_router_stats_sample()
        assert s2["wan_rx_kib_s"] == 0.0
        assert s2["wan_tx_kib_s"] == 0.0


def test_devices_and_meta_endpoint(auth_client):
    client, csrf = auth_client
    fake_out = (
        "===LEASES===\n"
        "12345 aa:bb:cc:dd:ee:02 192.168.1.55 guestphone *\n"
        "===NEIGH===\n"
        "192.168.1.55 lladdr aa:bb:cc:dd:ee:02 REACHABLE\n"
        "===DHCP===\n"
        "===W24===\n"
        "===W5===\n"
    )
    with patch.object(app_mod.router, "exec_cmd", return_value=(fake_out, "", 0)):
        r = client.get("/api/devices")
        assert r.status_code == 200
        d = r.get_json()
        assert d["unknown_count"] == 1

        # Mark device known with note & icon
        rm = client.post(
            "/api/devices/meta",
            json={"mac": "aa:bb:cc:dd:ee:02", "known": True, "note": "Мой телефон", "icon": "📱"},
            headers={"X-CSRF-Token": csrf},
        )
        assert rm.status_code == 200
        assert rm.get_json()["meta"]["known"] == 1

        r2 = client.get("/api/devices")
        d2 = r2.get_json()
        assert d2["unknown_count"] == 0
        assert d2["devices"][0]["note"] == "Мой телефон"
        assert d2["devices"][0]["icon"] == "📱"


def test_tv_mocked_and_samsung_config(auth_client):
    client, csrf = auth_client
    with patch.object(tv_control, "_tcp_open", return_value=False):
        r_lg = client.get("/api/tv/lg/status")
        assert r_lg.status_code == 200
        assert r_lg.get_json()["online"] is False

        r_sam = client.get("/api/tv/samsung/status")
        assert r_sam.status_code == 200
        assert r_sam.get_json()["online"] is False

    r_cfg = client.post(
        "/api/tv/samsung/config",
        json={"samsung_token": "tok123", "samsung_session_id": "sid456"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_cfg.status_code == 200
    assert r_cfg.get_json()["ok"] is True


def test_speedtest_lock_returns_409_when_busy(auth_client):
    client, csrf = auth_client
    acquired = app_mod._speedtest_lock.acquire(blocking=False)
    assert acquired is True
    try:
        r = client.post("/api/net/speedtest", json={}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 409
    finally:
        app_mod._speedtest_lock.release()
