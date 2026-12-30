"""Local allowlisted home scenarios with per-step timeout, cancellation, and SQLite audit log."""

from __future__ import annotations

import datetime
import inspect
import json
import logging
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable

import monitor

logger = logging.getLogger("home_admin.scenarios")

ALLOWED_ACTIONS: set[str] = {
    "tv_lg_wol",
    "tv_lg_power_off",
    "tv_lg_volume",
    "tv_samsung_key",
    "podkop_check",
    "adblock_pause",
    "adblock_resume",
    "diag_internet",
    "backup_run",
    "wol",
}

DEFAULT_SCENARIOS = [
    {
        "name": "Кино",
        "description": "Включить LG TV по Wake-on-LAN и проверить состояние интернета",
        "icon": "🎬",
        "favorite": 1,
        "steps": [
            {"action": "tv_lg_wol", "params": {}, "timeout_sec": 10},
            {"action": "diag_internet", "params": {}, "timeout_sec": 10},
        ],
    },
    {
        "name": "Проверка сети",
        "description": "Послойная диагностика интернета и проверка статуса Podkop",
        "icon": "🩺",
        "favorite": 1,
        "steps": [
            {"action": "diag_internet", "params": {}, "timeout_sec": 10},
            {"action": "podkop_check", "params": {}, "timeout_sec": 10},
        ],
    },
    {
        "name": "Ночной режим",
        "description": "Выключить LG TV",
        "icon": "🌙",
        "favorite": 1,
        "steps": [
            {"action": "tv_lg_power_off", "params": {}, "timeout_sec": 12},
        ],
    },
]

MAX_CONCURRENT_RUNS = 3


class ScenarioBusyError(RuntimeError):
    """Raised when max concurrent scenarios or same-device lock prevents starting a run."""


def _action_device_key(action: str) -> str | None:
    if action.startswith("tv_lg_"):
        return "tv_lg"
    if action.startswith("tv_samsung_"):
        return "tv_samsung"
    if action == "backup_run":
        return "backup"
    if action in ("adblock_pause", "adblock_resume"):
        return "adblock"
    if action == "wol":
        return "wol"
    return None


_runs_lock = threading.Lock()
_active_cancels: dict[str, threading.Event] = {}
_active_threads: dict[str, threading.Thread] = {}
_active_scenario_ids: dict[str, int] = {}
_active_devices: dict[str, set[str]] = {}


def recover_interrupted_runs() -> int:
    """Mark leftover running scenario_runs from a previous process as interrupted/result_unknown."""
    conn = _connect()
    try:
        rows = conn.execute("SELECT id, steps_status_json FROM scenario_runs WHERE status = 'running'").fetchall()
        recovered = 0
        now = _now_iso()
        for row in rows:
            try:
                steps = json.loads(row["steps_status_json"] or "[]")
            except Exception:
                steps = []
            for s in steps:
                if s.get("status") == "running":
                    s["status"] = "result_unknown"
                    s["message"] = "Панель была перезапущена во время выполнения шага (результат неизвестен)"
                elif s.get("status") == "pending":
                    s["status"] = "skipped"
                    s["message"] = "Прервано перезапуском панели"
            conn.execute(
                "UPDATE scenario_runs SET status=?, finished_at=?, steps_status_json=?, error=? WHERE id=? AND status='running'",
                ("interrupted", now, json.dumps(steps, ensure_ascii=False), "Прервано перезапуском панели (result_unknown)", row["id"]),
            )
            recovered += 1
        conn.commit()
        return recovered
    finally:
        conn.close()


def _now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_scenarios_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scenarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            icon TEXT DEFAULT '⚡',
            favorite INTEGER DEFAULT 1,
            steps_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scenario_runs (
            id TEXT PRIMARY KEY,
            scenario_id INTEGER,
            scenario_name TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            steps_status_json TEXT NOT NULL,
            error TEXT DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scenario_runs_started ON scenario_runs (started_at DESC)")

    count = conn.execute("SELECT COUNT(*) FROM scenarios").fetchone()[0]
    if count == 0:
        now = _now_iso()
        for sc in DEFAULT_SCENARIOS:
            conn.execute(
                """INSERT INTO scenarios (name, description, icon, favorite, steps_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    sc["name"],
                    sc["description"],
                    sc["icon"],
                    sc["favorite"],
                    json.dumps(sc["steps"], ensure_ascii=False),
                    now,
                    now,
                ),
            )


def validate_steps(steps: Any) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not (1 <= len(steps) <= 15):
        raise ValueError("Сценарий должен содержать от 1 до 15 шагов")
    cleaned: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Шаг #{idx + 1} должен быть объектом")
        action = str(step.get("action") or "").strip()
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"Запрещённое или неизвестное действие: {action!r}")
        params = step.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"Параметры шага #{idx + 1} должны быть объектом")
        try:
            timeout_sec = float(step.get("timeout_sec", 15.0))
        except (TypeError, ValueError):
            timeout_sec = 15.0
        timeout_sec = max(0.05, min(60.0, timeout_sec))
        cleaned.append({"action": action, "params": params, "timeout_sec": timeout_sec})
    return cleaned


def _connect() -> sqlite3.Connection:
    monitor.init_db()
    conn = sqlite3.connect(monitor.HISTORY_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def _row_to_scenario(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"] or "",
        "icon": row["icon"] or "⚡",
        "favorite": bool(row["favorite"]),
        "steps": json.loads(row["steps_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_scenarios() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM scenarios ORDER BY favorite DESC, id ASC").fetchall()
        return [_row_to_scenario(r) for r in rows]
    finally:
        conn.close()


def get_scenario(scenario_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM scenarios WHERE id = ?", (int(scenario_id),)).fetchone()
        return _row_to_scenario(row) if row else None
    finally:
        conn.close()


def save_scenario(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()[:64]
    if not name:
        raise ValueError("Укажите название сценария")
    description = str(payload.get("description") or "").strip()[:200]
    icon = str(payload.get("icon") or "⚡").strip()[:8] or "⚡"
    favorite = 1 if payload.get("favorite", True) else 0
    steps = validate_steps(payload.get("steps"))
    steps_json = json.dumps(steps, ensure_ascii=False)
    now = _now_iso()
    sc_id = payload.get("id")

    conn = _connect()
    try:
        if sc_id is not None:
            existing = conn.execute("SELECT id FROM scenarios WHERE id = ?", (int(sc_id),)).fetchone()
            if existing is None:
                raise KeyError("Сценарий не найден")
            conn.execute(
                """UPDATE scenarios
                   SET name=?, description=?, icon=?, favorite=?, steps_json=?, updated_at=?
                   WHERE id=?""",
                (name, description, icon, favorite, steps_json, now, int(sc_id)),
            )
            target_id = int(sc_id)
        else:
            cur = conn.execute(
                """INSERT INTO scenarios (name, description, icon, favorite, steps_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (name, description, icon, favorite, steps_json, now, now),
            )
            target_id = int(cur.lastrowid)
        conn.commit()
        row = conn.execute("SELECT * FROM scenarios WHERE id = ?", (target_id,)).fetchone()
        return _row_to_scenario(row)
    finally:
        conn.close()


def delete_scenario(scenario_id: int) -> bool:
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM scenarios WHERE id = ?", (int(scenario_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_runs(limit: int = 30) -> list[dict[str, Any]]:
    lim = max(1, min(200, int(limit or 30)))
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM scenario_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (lim,),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "id": r["id"],
                "scenario_id": r["scenario_id"],
                "scenario_name": r["scenario_name"],
                "status": r["status"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "steps_status": json.loads(r["steps_status_json"]),
                "error": r["error"] or "",
            })
        return out
    finally:
        conn.close()


def get_run(run_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM scenario_runs WHERE id = ?", (str(run_id),)).fetchone()
        if r is None:
            return None
        return {
            "id": r["id"],
            "scenario_id": r["scenario_id"],
            "scenario_name": r["scenario_name"],
            "status": r["status"],
            "started_at": r["started_at"],
            "finished_at": r["finished_at"],
            "steps_status": json.loads(r["steps_status_json"]),
            "error": r["error"] or "",
        }
    finally:
        conn.close()


def _default_execute_action(action: str, params: dict[str, Any]) -> tuple[bool, str]:
    import app as app_mod

    if action == "tv_lg_wol":
        ok, res = app_mod.tv_control.lg_command("wol")
        return ok, str(res.get("message") or res.get("error") or "")
    if action == "tv_lg_power_off":
        ok, res = app_mod.tv_control.lg_command("power_off")
        return ok, str(res.get("message") or res.get("error") or "")
    if action == "tv_lg_volume":
        sub = str(params.get("action") or "mute")
        ok, res = app_mod.tv_control.lg_command(sub, params)
        return ok, str(res.get("message") or res.get("error") or "")
    if action == "tv_samsung_key":
        key = str(params.get("key") or "KEY_POWER")
        ok, res = app_mod.tv_control.samsung_send_key(key)
        return ok, str(res.get("message") or res.get("error") or "")
    if action == "podkop_check":
        st = app_mod._is_podkop_running()
        return st == "running", f"Podkop: {st}"
    if action == "adblock_pause":
        _, _, code = app_mod.router.exec_cmd("/etc/init.d/adblock-fast stop 2>&1", timeout=15, slow=True, retry_policy="write")
        return code == 0, "adblock-fast приостановлен" if code == 0 else "Ошибка остановки adblock-fast"
    if action == "adblock_resume":
        _, _, code = app_mod.router.exec_cmd("/etc/init.d/adblock-fast start 2>&1", timeout=20, slow=True, retry_policy="write")
        return code == 0, "adblock-fast возобновлён" if code == 0 else "Ошибка запуска adblock-fast"
    if action == "diag_internet":
        h = app_mod.monitor.get_monitor_health()
        return True, f"Монитор: {h.get('state', 'unknown')}"
    if action == "backup_run":
        import os
        import sys
        if not app_mod.os.path.exists(app_mod.BACKUP_SCRIPT):
            return False, "Скрипт backup_router.py не найден"
        res = app_mod.subprocess.run(
            [sys.executable, app_mod.BACKUP_SCRIPT],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=app_mod.subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return res.returncode == 0, (res.stdout + res.stderr).strip()[:160]
    if action == "wol":
        mac = str(params.get("mac") or app_mod.load_devices_config().get("pc", {}).get("mac") or "").strip()
        if not mac or not app_mod.MAC_RE.match(mac):
            return False, "Некорректный MAC-адрес для WoL"
        app_mod.tv_control.send_wol(mac)
        return True, f"WoL отправлен на {mac}"
    raise ValueError(f"Unknown action: {action}")


def _update_run_row(run_id: str, status: str, steps_status: list[dict], finished_at: str | None = None, error: str = "") -> None:
    conn = _connect()
    try:
        conn.execute(
            """UPDATE scenario_runs
               SET status=?, finished_at=?, steps_status_json=?, error=?
               WHERE id=?""",
            (status, finished_at, json.dumps(steps_status, ensure_ascii=False), error[:300], run_id),
        )
        conn.commit()
    finally:
        conn.close()


def _execute_step_with_timeout(fn: Callable[[], tuple[bool, str]], timeout_sec: float) -> tuple[str, bool, str]:
    """Execute a step with timeout. Returns (status, ok, message) where status is ok|error|result_unknown."""
    done = threading.Event()
    box: dict[str, Any] = {}

    def _worker():
        try:
            box["result"] = fn()
        except Exception as e:
            box["error"] = e
        finally:
            done.set()

    t = threading.Thread(target=_worker, name="ScenarioStep", daemon=True)
    t.start()
    if not done.wait(timeout=timeout_sec):
        return "result_unknown", False, f"Таймаут шага ({timeout_sec:.1f} с): действие продолжает выполняться, результат неизвестен (result_unknown)"
    if "error" in box:
        exc = box["error"]
        return "error", False, f"{type(exc).__name__}: {str(exc)[:120]}"
    res = box.get("result")
    if isinstance(res, tuple) and len(res) == 2:
        ok = bool(res[0])
        return ("ok" if ok else "error"), ok, str(res[1])
    return "ok", True, str(res or "OK")


def _invoke_executor(executor_fn, params: dict[str, Any], timeout_sec: float, cancel_evt: threading.Event):
    try:
        sig = inspect.signature(executor_fn)
        kw: dict[str, Any] = {}
        if "timeout_sec" in sig.parameters:
            kw["timeout_sec"] = timeout_sec
        if "deadline" in sig.parameters:
            kw["deadline"] = time.monotonic() + timeout_sec
        if "cancel_event" in sig.parameters:
            kw["cancel_event"] = cancel_evt
        return executor_fn(params, **kw)
    except (TypeError, ValueError):
        return executor_fn(params)


def run_scenario(
    scenario_id: int,
    executors: dict[str, Callable[[dict[str, Any]], tuple[bool, str]]] | None = None,
    async_run: bool = False,
) -> dict[str, Any]:
    sc = get_scenario(scenario_id)
    if sc is None:
        raise KeyError("Сценарий не найден")

    steps = validate_steps(sc["steps"])
    run_id = uuid.uuid4().hex[:12]
    started_at = _now_iso()
    steps_status = [
        {"index": i, "action": s["action"], "status": "pending", "message": ""}
        for i, s in enumerate(steps)
    ]

    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO scenario_runs (id, scenario_id, scenario_name, status, started_at, finished_at, steps_status_json, error)
               VALUES (?, ?, ?, 'running', ?, NULL, ?, '')""",
            (run_id, sc["id"], sc["name"], started_at, json.dumps(steps_status, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    needed_devices = {dk for s in steps if (dk := _action_device_key(s["action"])) is not None}
    cancel_evt = threading.Event()
    with _runs_lock:
        if len(_active_cancels) >= MAX_CONCURRENT_RUNS:
            raise ScenarioBusyError("Достигнут лимит одновременных сценариев, подождите завершения")
        busy_devs = set().union(*_active_devices.values()) if _active_devices else set()
        conflict = needed_devices & busy_devs
        if conflict:
            raise ScenarioBusyError(f"Устройство уже занято другим сценарием ({sorted(conflict)[0]})")
        if int(scenario_id) in _active_scenario_ids.values():
            raise ScenarioBusyError("Этот сценарий уже выполняется")
        _active_cancels[run_id] = cancel_evt
        _active_devices[run_id] = needed_devices
        _active_scenario_ids[run_id] = int(scenario_id)

    def _run_body():
        final_status = "ok"
        final_error = ""
        try:
            for i, step in enumerate(steps):
                if cancel_evt.is_set():
                    for j in range(i, len(steps_status)):
                        steps_status[j]["status"] = "canceled"
                        steps_status[j]["message"] = "Отменено пользователем"
                    final_status = "canceled"
                    final_error = "Отменено пользователем"
                    break

                steps_status[i]["status"] = "running"
                _update_run_row(run_id, "running", steps_status)

                action = step["action"]
                params = step["params"]
                timeout_sec = step["timeout_sec"]

                if executors and action in executors:
                    fn = lambda a=action, p=params, ts=timeout_sec: _invoke_executor(executors[a], p, ts, cancel_evt)  # noqa: E731
                else:
                    fn = lambda a=action, p=params: _default_execute_action(a, p)  # noqa: E731

                step_status, ok, msg = _execute_step_with_timeout(fn, timeout_sec)
                if step_status == "result_unknown":
                    steps_status[i]["status"] = "error"
                    steps_status[i]["outcome"] = "result_unknown"
                    steps_status[i]["result_unknown"] = True
                    steps_status[i]["message"] = msg
                    final_status = "error"
                    final_error = msg
                    break
                if cancel_evt.is_set():
                    steps_status[i]["status"] = "canceled"
                    steps_status[i]["message"] = "Отменено пользователем"
                    for j in range(i + 1, len(steps_status)):
                        steps_status[j]["status"] = "canceled"
                        steps_status[j]["message"] = "Отменено пользователем"
                    final_status = "canceled"
                    final_error = "Отменено пользователем"
                    break

                if ok:
                    steps_status[i]["status"] = "ok"
                    steps_status[i]["message"] = msg
                else:
                    steps_status[i]["status"] = "error"
                    steps_status[i]["outcome"] = "failed"
                    steps_status[i]["message"] = msg
                    final_status = "error"
                    final_error = msg
                    break

            finished_at = _now_iso()
            _update_run_row(run_id, final_status, steps_status, finished_at=finished_at, error=final_error)
            try:
                sev = "info" if final_status == "ok" else ("warning" if final_status == "canceled" else "error")
                monitor.record_system_event(
                    category="scenario",
                    severity=sev,
                    title=f"Сценарий «{sc['name']}»: {final_status}",
                    details=final_error or f"Выполнено шагов: {sum(1 for s in steps_status if s['status'] == 'ok')}/{len(steps_status)}",
                )
            except Exception:
                pass
        finally:
            with _runs_lock:
                _active_cancels.pop(run_id, None)
                _active_threads.pop(run_id, None)
                _active_devices.pop(run_id, None)
                _active_scenario_ids.pop(run_id, None)

    if async_run:
        t = threading.Thread(target=_run_body, name=f"ScenarioRun-{run_id}", daemon=True)
        with _runs_lock:
            _active_threads[run_id] = t
        t.start()
        return get_run(run_id) or {"id": run_id, "status": "running", "steps_status": steps_status}

    _run_body()
    return get_run(run_id) or {"id": run_id, "status": "error", "steps_status": steps_status}


def cancel_run(run_id: str) -> bool:
    with _runs_lock:
        evt = _active_cancels.get(run_id)
        if evt is not None:
            evt.set()
    run = get_run(run_id)
    if run is None:
        return False
    if run["status"] == "running":
        steps = run["steps_status"]
        for s in steps:
            if s["status"] in ("pending", "running"):
                s["status"] = "canceled"
                s["message"] = "Отменено пользователем"
        _update_run_row(run_id, "canceled", steps, finished_at=_now_iso(), error="Отменено пользователем")
        return True
    return evt is not None
