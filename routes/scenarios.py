"""Local home scenarios CRUD, execution, run history, and cancellation routes."""

from flask import Blueprint, jsonify, request

from services import scenarios

bp = Blueprint("scenarios", __name__)


@bp.route("/api/scenarios", methods=["GET", "POST"])
def api_scenarios():
    if request.method == "GET":
        return jsonify({
            "scenarios": scenarios.list_scenarios(),
            "allowed_actions": sorted(scenarios.ALLOWED_ACTIONS),
        })
    body = request.get_json(silent=True) or {}
    try:
        saved = scenarios.save_scenario(body)
        return jsonify({"ok": True, "scenario": saved})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404


@bp.route("/api/scenarios/<int:scenario_id>", methods=["DELETE"])
def api_scenarios_delete(scenario_id: int):
    deleted = scenarios.delete_scenario(scenario_id)
    if not deleted:
        return jsonify({"ok": False, "error": "Сценарий не найден"}), 404
    return jsonify({"ok": True})


@bp.route("/api/scenarios/<int:scenario_id>/run", methods=["POST"])
def api_scenarios_run(scenario_id: int):
    body = request.get_json(silent=True) or {}
    async_run = bool(body.get("async", False))
    try:
        run = scenarios.run_scenario(scenario_id, async_run=async_run)
        return jsonify({"ok": run["status"] in ("ok", "running"), "run": run})
    except scenarios.ScenarioBusyError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.route("/api/scenarios/runs")
def api_scenarios_runs():
    try:
        limit = int(request.args.get("limit", 30))
    except ValueError:
        limit = 30
    return jsonify({"runs": scenarios.list_runs(limit=limit)})


@bp.route("/api/scenarios/runs/<run_id>")
def api_scenarios_run_detail(run_id: str):
    run = scenarios.get_run(run_id)
    if run is None:
        return jsonify({"ok": False, "error": "Запуск сценария не найден"}), 404
    return jsonify({"ok": True, "run": run})


@bp.route("/api/scenarios/runs/<run_id>/cancel", methods=["POST"])
def api_scenarios_run_cancel(run_id: str):
    ok = scenarios.cancel_run(run_id)
    if not ok:
        return jsonify({"ok": False, "error": "Запуск не найден или уже завершён"}), 404
    return jsonify({"ok": True, "run": scenarios.get_run(run_id)})
