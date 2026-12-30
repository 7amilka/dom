"""Release v1.4 B3 tests — Visual Scenario Editor & Async Run Details."""
import threading
import time

import pytest

from services import scenarios as sc_mod


def _wait_terminal(run_id: str, timeout: float = 4.0):
    deadline = time.monotonic() + timeout
    run = None
    while time.monotonic() < deadline:
        run = sc_mod.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.02)
    return run


def test_scenario_editor_roundtrip(auth_client):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    payload = {
        "name": "Вечерний уют",
        "description": "Проверка сети и Adblock",
        "icon": "🌙",
        "steps": [
            {"action": "diag_internet", "params": {}, "timeout_sec": 8},
            {"action": "adblock_pause", "params": {"minutes": 10}, "timeout_sec": 12},
        ],
    }
    r = client.post("/api/scenarios", json=payload, headers=hdr)
    assert r.status_code == 200
    sid = r.get_json()["scenario"]["id"]

    r2 = client.get("/api/scenarios")
    found = [s for s in r2.get_json()["scenarios"] if s["id"] == sid]
    assert len(found) == 1
    assert found[0]["name"] == "Вечерний уют"
    assert len(found[0]["steps"]) == 2
    assert found[0]["steps"][1]["params"]["minutes"] == 10

    payload["id"] = sid
    payload["name"] = "Ночной уют"
    r3 = client.post("/api/scenarios", json=payload, headers=hdr)
    assert r3.status_code == 200
    r4 = client.get("/api/scenarios")
    updated = [s for s in r4.get_json()["scenarios"] if s["id"] == sid][0]
    assert updated["name"] == "Ночной уют"

    r5 = client.delete(f"/api/scenarios/{sid}", json={}, headers=hdr)
    assert r5.status_code == 200


def test_scenario_reorder(auth_client):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    r = client.post("/api/scenarios", json={
        "name": "Порядок шагов",
        "steps": [
            {"action": "diag_internet", "params": {}},
            {"action": "podkop_check", "params": {}},
        ],
    }, headers=hdr)
    sid = r.get_json()["scenario"]["id"]
    r2 = client.post("/api/scenarios", json={
        "id": sid,
        "name": "Порядок шагов",
        "steps": [
            {"action": "podkop_check", "params": {}},
            {"action": "diag_internet", "params": {}},
        ],
    }, headers=hdr)
    assert r2.status_code == 200
    sc = [s for s in client.get("/api/scenarios").get_json()["scenarios"] if s["id"] == sid][0]
    assert [st["action"] for st in sc["steps"]] == ["podkop_check", "diag_internet"]


def test_scenario_async_returns_quickly(auth_client, monkeypatch):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    gate = threading.Event()

    def slow_exec(action, params):
        gate.wait(timeout=3.0)
        return True, "done"

    monkeypatch.setattr(sc_mod, "_default_execute_action", slow_exec)
    saved = sc_mod.save_scenario({"name": "Async Fast", "steps": [{"action": "diag_internet", "params": {}}]})

    t0 = time.monotonic()
    r = client.post(f"/api/scenarios/{saved['id']}/run", json={"async": True}, headers=hdr)
    dt = time.monotonic() - t0
    assert r.status_code == 200
    assert dt < 0.8
    run_id = r.get_json()["run"]["id"]

    gate.set()
    final_run = _wait_terminal(run_id)
    assert final_run["status"] == "ok"


def test_scenario_run_details(auth_client, monkeypatch):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    monkeypatch.setattr(sc_mod, "_default_execute_action", lambda a, p: (True, f"{a}:ok"))
    saved = sc_mod.save_scenario({"name": "Details Test", "steps": [
        {"action": "diag_internet", "params": {}},
        {"action": "podkop_check", "params": {}},
    ]})
    r = client.post(f"/api/scenarios/{saved['id']}/run", json={}, headers=hdr)
    run_id = r.get_json()["run"]["id"]

    rd = client.get(f"/api/scenarios/runs/{run_id}")
    assert rd.status_code == 200
    run = rd.get_json()["run"]
    assert run["id"] == run_id
    assert run["status"] == "ok"
    assert len(run["steps_status"]) == 2
    assert all(s["status"] == "ok" for s in run["steps_status"])

    r404 = client.get("/api/scenarios/runs/nonexistent-run-id")
    assert r404.status_code == 404


def test_scenario_cancel_between_steps(auth_client, monkeypatch):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    step1_started = threading.Event()
    release_step1 = threading.Event()

    def exec_fn(action, params):
        if action == "diag_internet":
            step1_started.set()
            release_step1.wait(timeout=3.0)
            return True, "step1 ok"
        return True, "step2 ok"

    monkeypatch.setattr(sc_mod, "_default_execute_action", exec_fn)
    saved = sc_mod.save_scenario({"name": "Cancel Mid", "steps": [
        {"action": "diag_internet", "params": {}},
        {"action": "podkop_check", "params": {}},
    ]})
    r = client.post(f"/api/scenarios/{saved['id']}/run", json={"async": True}, headers=hdr)
    run_id = r.get_json()["run"]["id"]
    assert step1_started.wait(timeout=2.0)

    rc = client.post(f"/api/scenarios/runs/{run_id}/cancel", json={}, headers=hdr)
    assert rc.status_code == 200
    release_step1.set()

    final_run = _wait_terminal(run_id)
    assert final_run["status"] == "canceled"
    assert final_run["steps_status"][1]["status"] == "canceled"


def test_scenario_device_busy(isolated_env, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_lg(action, params):
        entered.set()
        release.wait(timeout=3.0)
        return True, "ok"

    monkeypatch.setattr(sc_mod, "_default_execute_action", slow_lg)
    s1 = sc_mod.save_scenario({"name": "LG A", "steps": [{"action": "tv_lg_wol", "params": {}}]})
    s2 = sc_mod.save_scenario({"name": "LG B", "steps": [{"action": "tv_lg_volume", "params": {"action": "mute"}}]})

    run1 = sc_mod.run_scenario(s1["id"], async_run=True)
    assert entered.wait(timeout=2.0)
    try:
        with pytest.raises(sc_mod.ScenarioBusyError):
            sc_mod.run_scenario(s2["id"], async_run=False)
    finally:
        release.set()
        _wait_terminal(run1["id"])


def test_scenario_restart_recovery(isolated_env):
    now_str = "2026-12-30 10:00:00"
    conn = sc_mod._connect()
    try:
        conn.execute(
            "INSERT INTO scenario_runs (id, scenario_id, scenario_name, status, started_at, steps_status_json) VALUES (?, ?, ?, ?, ?, ?)",
            ("orphan-run-v14", 1, "Orphan", "running", now_str, "[]"),
        )
        conn.commit()
    finally:
        conn.close()
    recovered = sc_mod.recover_interrupted_runs()
    assert recovered >= 1
    run = sc_mod.get_run("orphan-run-v14")
    assert run["status"] == "interrupted"


def test_scenario_unknown_result_stops_dependents(isolated_env, monkeypatch):
    called = []
    release = threading.Event()

    def exec_fn(action, params):
        called.append(action)
        if action == "tv_lg_wol":
            release.wait(timeout=0.4)
            return True, "late"
        return True, "ok"

    monkeypatch.setattr(sc_mod, "_default_execute_action", exec_fn)
    saved = sc_mod.save_scenario({"name": "Unknown Stops", "steps": [
        {"action": "tv_lg_wol", "params": {}, "timeout_sec": 0.05},
        {"action": "podkop_check", "params": {}, "timeout_sec": 5},
    ]})
    run = sc_mod.run_scenario(saved["id"], async_run=False)
    release.set()
    assert run["steps_status"][0]["outcome"] == "result_unknown"
    assert run["steps_status"][1]["status"] in ("pending", "skipped")
    assert "podkop_check" not in called


def test_scenario_no_duplicate_launch(auth_client, monkeypatch):
    client, csrf = auth_client
    hdr = {"X-CSRF-Token": csrf}
    entered = threading.Event()
    release = threading.Event()

    def slow_exec(action, params):
        entered.set()
        release.wait(timeout=3.0)
        return True, "ok"

    monkeypatch.setattr(sc_mod, "_default_execute_action", slow_exec)
    saved = sc_mod.save_scenario({"name": "No Dup", "steps": [{"action": "diag_internet", "params": {}}]})

    r1 = client.post(f"/api/scenarios/{saved['id']}/run", json={"async": True}, headers=hdr)
    assert r1.status_code == 200
    assert entered.wait(timeout=2.0)

    r2 = client.post(f"/api/scenarios/{saved['id']}/run", json={"async": True}, headers=hdr)
    assert r2.status_code == 409

    release.set()
    _wait_terminal(r1.get_json()["run"]["id"])
