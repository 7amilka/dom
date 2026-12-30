import threading
import time
import pytest

import monitor
from services import scenarios


def test_scenarios_crud_and_validation(auth_client):
    client, csrf = auth_client

    # Default 3 scenarios seeded automatically
    r = client.get("/api/scenarios")
    assert r.status_code == 200
    data = r.get_json()
    assert len(data["scenarios"]) == 3
    assert "diag_internet" in data["allowed_actions"]

    # Create new scenario
    rc = client.post(
        "/api/scenarios",
        json={
            "name": "Утро",
            "description": "Проверка сети утром",
            "icon": "☀️",
            "steps": [{"action": "diag_internet", "params": {}, "timeout_sec": 5}],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert rc.status_code == 200
    sc = rc.get_json()["scenario"]
    sc_id = sc["id"]
    assert sc["name"] == "Утро"

    # Update existing scenario
    ru = client.post(
        "/api/scenarios",
        json={
            "id": sc_id,
            "name": "Утро (обновлён)",
            "steps": [{"action": "diag_internet"}, {"action": "podkop_check"}],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert ru.status_code == 200
    assert ru.get_json()["scenario"]["name"] == "Утро (обновлён)"
    assert len(ru.get_json()["scenario"]["steps"]) == 2

    # Empty steps rejected with 400
    rb = client.post(
        "/api/scenarios",
        json={"name": "Пустой", "steps": []},
        headers={"X-CSRF-Token": csrf},
    )
    assert rb.status_code == 400

    # Delete scenario
    rd = client.delete(f"/api/scenarios/{sc_id}", json={}, headers={"X-CSRF-Token": csrf})
    assert rd.status_code == 200
    assert scenarios.get_scenario(sc_id) is None


def test_scenarios_sequential_step_execution(isolated_env):
    sc = scenarios.save_scenario({
        "name": "Порядок",
        "steps": [
            {"action": "diag_internet", "timeout_sec": 5},
            {"action": "podkop_check", "timeout_sec": 5},
        ],
    })
    order = []
    executors = {
        "diag_internet": lambda p: (order.append("step1") or True, "diag ok"),
        "podkop_check": lambda p: (order.append("step2") or True, "podkop ok"),
    }
    run = scenarios.run_scenario(sc["id"], executors=executors)
    assert run["status"] == "ok"
    assert order == ["step1", "step2"]
    assert [s["status"] for s in run["steps_status"]] == ["ok", "ok"]
    evs = monitor.get_system_events(category="scenario", limit=5)
    assert any("Порядок" in e["title"] for e in evs)


def test_scenarios_per_step_timeout(isolated_env):
    sc = scenarios.save_scenario({
        "name": "Таймаут",
        "steps": [
            {"action": "diag_internet", "timeout_sec": 0.1},
            {"action": "podkop_check", "timeout_sec": 2.0},
        ],
    })
    gate = threading.Event()
    second_ran = {"v": False}

    def slow_step(p):
        gate.wait(timeout=1.5)
        return True, "too late"

    def second_step(p):
        second_ran["v"] = True
        return True, "ok"

    run = scenarios.run_scenario(
        sc["id"],
        executors={"diag_internet": slow_step, "podkop_check": second_step},
    )
    gate.set()
    assert run["status"] == "error"
    assert run["steps_status"][0]["status"] == "error"
    assert "таймаут" in run["steps_status"][0]["message"].lower()
    assert run["steps_status"][1]["status"] == "pending"
    assert second_ran["v"] is False


def test_scenarios_run_cancellation(auth_client):
    client, csrf = auth_client
    sc = scenarios.save_scenario({
        "name": "Отменяемый",
        "steps": [
            {"action": "diag_internet", "timeout_sec": 5},
            {"action": "podkop_check", "timeout_sec": 5},
        ],
    })
    started = threading.Event()
    release = threading.Event()

    def blocking_step(p):
        started.set()
        release.wait(timeout=3.0)
        return True, "done"

    run = scenarios.run_scenario(
        sc["id"],
        executors={"diag_internet": blocking_step, "podkop_check": lambda p: (True, "ok")},
        async_run=True,
    )
    assert started.wait(timeout=2.0)

    rc = client.post(f"/api/scenarios/runs/{run['id']}/cancel", json={}, headers={"X-CSRF-Token": csrf})
    release.set()
    assert rc.status_code == 200
    time.sleep(0.1)

    final_run = scenarios.get_run(run["id"])
    assert final_run["status"] == "canceled"
    assert all(s["status"] == "canceled" for s in final_run["steps_status"])


def test_scenarios_disallow_unknown_action(auth_client):
    client, csrf = auth_client
    r = client.post(
        "/api/scenarios",
        json={
            "name": "Опасный",
            "steps": [{"action": "shell_exec", "params": {"cmd": "rm -rf /"}}],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 400
    assert r.get_json()["ok"] is False

    with pytest.raises(ValueError):
        scenarios.validate_steps([{"action": "arbitrary_cmd"}])
