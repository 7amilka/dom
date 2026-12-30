import threading
import time
from unittest.mock import patch

import tv_control


def test_tv_offline_and_no_response_states(isolated_env):
    with patch.object(tv_control, "_tcp_open", return_value=False):
        lg = tv_control.lg_status()
        sam = tv_control.samsung_status()
    assert lg["online"] is False and lg["state"] == "off"
    assert sam["online"] is False and sam["state"] == "off"

    # Simulated failure sets no_response state on LG
    with patch.object(tv_control, "lg_status", return_value={"online": True, "paired": True, "ip": "192.0.2.2", "mac": "02:00:00:00:00:02", "state": "ready"}), \
         patch.object(tv_control, "_run_lg_coro", side_effect=RuntimeError("tv unreachable")):
        ok, res = tv_control.lg_command("vol_up")
    assert ok is False
    assert res.get("state") == "no_response"
    assert tv_control._lg_queue.get_state() == "no_response"


def test_tv_queue_timeout_handling():
    q = tv_control._TVCommandQueue("test_to", max_pending=5, default_timeout=0.1)
    gate = threading.Event()

    def slow_cmd():
        gate.wait(timeout=1.0)
        return True, {"message": "late"}

    ok, res = q.submit(slow_cmd, timeout=0.08)
    gate.set()
    assert ok is False
    assert "таймаут" in res["error"].lower()
    assert q.get_state() == "no_response"


def test_tv_queue_sequential_ordering_and_cap():
    q = tv_control._TVCommandQueue("test_ord", max_pending=2, default_timeout=3.0)
    gate = threading.Event()
    order = []

    def first():
        order.append("start_1")
        gate.wait(timeout=1.0)
        order.append("end_1")
        return True, {"n": 1}

    def second():
        order.append("run_2")
        return True, {"n": 2}

    def third():
        order.append("run_3")
        return True, {"n": 3}

    results = {}

    def run_in_thread(key, fn):
        results[key] = q.submit(fn)

    t1 = threading.Thread(target=run_in_thread, args=("r1", first))
    t1.start()
    time.sleep(0.05)  # t1 is now executing in worker; queue has 0 pending

    t2 = threading.Thread(target=run_in_thread, args=("r2", second))
    t3 = threading.Thread(target=run_in_thread, args=("r3", third))
    t2.start()
    time.sleep(0.02)
    t3.start()
    time.sleep(0.03)  # queue now has 2 pending (full!)

    # 4th submission must be rejected immediately because max_pending=2
    ok_cap, res_cap = q.submit(lambda: (True, {"n": 4}))
    assert ok_cap is False
    assert "переполнена" in res_cap["error"].lower()

    gate.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    t3.join(timeout=3.0)

    assert results["r1"] == (True, {"n": 1})
    assert results["r2"] == (True, {"n": 2})
    assert results["r3"] == (True, {"n": 3})
    assert order == ["start_1", "end_1", "run_2", "run_3"]


def test_tv_queue_error_isolation():
    q = tv_control._TVCommandQueue("test_iso", max_pending=5, default_timeout=2.0)

    def boom():
        raise ValueError("SECRET_INTERNAL_CRASH")

    ok1, res1 = q.submit(boom)
    assert ok1 is False
    assert "SECRET_INTERNAL_CRASH" not in res1["error"]

    # Subsequent command must still succeed cleanly
    ok2, res2 = q.submit(lambda: (True, {"message": "ok"}))
    assert ok2 is True and res2["message"] == "ok"
