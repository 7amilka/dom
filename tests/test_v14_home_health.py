"""Release v1.4 B1 tests — Home Pulse («Пульс дома»)."""
import json
import time

import app as app_mod
import monitor
from services.home_health import build_home_summary
from services.snapshots import SnapshotManager


def _ok_health():
    now = time.time()
    return {
        "state": "running",
        "monitor_ok": True,
        "age_sec": 3,
        "subsystems": {
            "wan": {"ok": True, "last_ok_ts": now, "error": None},
            "devices": {"ok": True, "last_ok_ts": now, "error": None},
            "podkop": {"ok": True, "last_ok_ts": now, "error": None},
        },
        "outbox": {"pending": 0, "failed": 0},
    }


def _seed_ok_snapshots(mgr: SnapshotManager):
    mgr.get("router_stats", lambda: {"cpu_pct": 12, "mem_pct": 30, "uptime": "3d"})
    mgr.get("devices", lambda: [{"mac": "AA:BB:CC:DD:EE:01", "online": True, "unknown": False}])


def test_home_summary_all_ok(isolated_env, tmp_path, monkeypatch):
    mgr = SnapshotManager()
    _seed_ok_snapshots(mgr)
    monkeypatch.setattr(monitor, "get_monitor_health", _ok_health)
    monkeypatch.setattr(monitor, "_wan_is_down", False)
    monkeypatch.setattr(monitor, "_last_podkop_state", "running")
    bdir = tmp_path / "backups"
    bdir.mkdir(exist_ok=True)
    (bdir / "backup-2026-12-30.tar.gz").write_bytes(b"ok")
    (bdir / "backup-2026-12-30.tar.gz.meta.json").write_text(
        json.dumps({"format_version": 2, "complete": True, "sha256": "abc"}), encoding="utf-8"
    )
    res = build_home_summary(mgr, monitor, backup_dir=bdir)
    assert res["state"] == "ok"
    assert res["summary"] == "Дома всё работает"
    assert res["issues"] == []
    assert res["components"]["tv"]["state"] == "ok"
    assert res["components"]["backup"]["state"] == "ok"


def test_home_summary_router_offline(isolated_env, tmp_path, monkeypatch):
    mgr = SnapshotManager()
    mgr.get("router_stats", lambda: {"error": "SSH timeout"})
    monkeypatch.setattr(monitor, "get_monitor_health", lambda: {
        "state": "running",
        "monitor_ok": True,
        "age_sec": 5,
        "subsystems": {
            "wan": {"ok": False, "last_ok_ts": None, "error": "WAN down"},
            "devices": {"ok": False, "last_ok_ts": None, "error": "SSH timeout"},
            "podkop": {"ok": False, "last_ok_ts": None, "error": "SSH timeout"},
        },
        "outbox": {"pending": 0, "failed": 0},
    })
    res = build_home_summary(mgr, monitor, backup_dir=tmp_path)
    assert res["state"] == "offline"
    assert res["components"]["router"]["state"] == "offline"
    issue_keys = [it["component"] for it in res["issues"]]
    assert "router" in issue_keys
    assert "podkop" not in issue_keys
    assert "dns" not in issue_keys


def test_home_summary_stale_snapshot(isolated_env, tmp_path, monkeypatch):
    clock = [1000.0]
    mgr = SnapshotManager(ttls={"router_stats": 10.0}, time_fn=lambda: clock[0])
    _seed_ok_snapshots(mgr)
    clock[0] += 600.0
    monkeypatch.setattr(monitor, "get_monitor_health", _ok_health)
    res = build_home_summary(mgr, monitor, backup_dir=tmp_path)
    assert res["components"]["router"]["state"] == "degraded"
    assert res["state"] in ("degraded", "unknown")
    assert any(it["component"] == "router" for it in res["issues"])


def test_home_summary_missing_data(isolated_env, tmp_path, monkeypatch):
    mgr = SnapshotManager()
    monkeypatch.setattr(monitor, "get_monitor_health", lambda: {
        "state": "starting",
        "monitor_ok": False,
        "age_sec": None,
        "subsystems": {},
        "outbox": {"pending": 0, "failed": 0},
    })
    monkeypatch.setattr(monitor, "_wan_is_down", False)
    monkeypatch.setattr(monitor, "_last_podkop_state", None)
    bdir = tmp_path / "missing_backups"
    res = build_home_summary(mgr, monitor, backup_dir=bdir)
    assert res["state"] == "unknown"
    assert res["components"]["router"]["state"] == "unknown"
    assert res["components"]["wan"]["state"] == "unknown"


def test_home_summary_no_new_network_io(auth_client, monkeypatch):
    client, _ = auth_client
    calls = []
    monkeypatch.setattr(app_mod.router, "exec_cmd", lambda *a, **k: calls.append(("ssh", a)))
    monkeypatch.setattr(monitor, "_ping_ok", lambda *a, **k: calls.append(("ping", a)))
    monkeypatch.setattr(monitor, "_ping_measure_ms", lambda *a, **k: calls.append(("ping_ms", a)))
    r = client.get("/api/home/summary")
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    assert "state" in data and "components" in data and "issues" in data
    assert calls == [], f"Unexpected network I/O during /api/home/summary: {calls}"


def test_home_summary_backup_incomplete(isolated_env, tmp_path, monkeypatch):
    mgr = SnapshotManager()
    _seed_ok_snapshots(mgr)
    monkeypatch.setattr(monitor, "get_monitor_health", _ok_health)
    bdir = tmp_path / "backups"
    bdir.mkdir(exist_ok=True)
    (bdir / "backup-2026-12-30.tar.gz").write_bytes(b"partial")
    (bdir / "backup-2026-12-30.tar.gz.meta.json").write_text(
        json.dumps({"format_version": 2, "complete": False}), encoding="utf-8"
    )
    res = build_home_summary(mgr, monitor, backup_dir=bdir)
    assert res["components"]["backup"]["state"] == "degraded"
    assert any(it["component"] == "backup" for it in res["issues"])
