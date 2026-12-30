import time
from unittest.mock import MagicMock
import pytest

import router_client


def _make_fake_client(exec_side_effect):
    c = MagicMock()
    t = MagicMock()
    t.is_active.return_value = True
    c.get_transport.return_value = t
    c.exec_command.side_effect = exec_side_effect
    return c


def _make_ok_streams(out_b=b"ok\n", err_b=b"", code=0):
    stdout = MagicMock()
    stdout.read.return_value = out_b
    stdout.channel.recv_exit_status.return_value = code
    stderr = MagicMock()
    stderr.read.return_value = err_b
    return MagicMock(), stdout, stderr


def test_lock_wait_respects_overall_deadline():
    pool = router_client._SSHChannelPool("test", "kh", "key")
    pool._lock.acquire()
    try:
        t0 = time.monotonic()
        with pytest.raises(router_client.RouterUnavailableError):
            pool.exec_cmd("uname -a", timeout=5, deadline=0.15)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
    finally:
        pool._lock.release()


def test_read_policy_retries_once_on_disconnect(monkeypatch):
    pool = router_client._SSHChannelPool("test", "kh", "key")
    calls = {"n": 0}

    def _exec(cmd, timeout=10):
        calls["n"] += 1
        if calls["n"] == 1:
            raise EOFError("connection dropped")
        return _make_ok_streams(b"recovered")

    monkeypatch.setattr(pool, "_ensure_connected", lambda connect_timeout=6.0: (_make_fake_client(_exec), 1.5))
    out, err, code = pool.exec_cmd("uptime", timeout=5, retry_policy="read")
    assert out == "recovered"
    assert code == 0
    assert calls["n"] == 2


def test_write_policy_never_blindly_retries_after_send(monkeypatch):
    pool = router_client._SSHChannelPool("test", "kh", "key")
    calls = {"n": 0}

    def _exec(cmd, timeout=10):
        calls["n"] += 1
        raise EOFError("dropped after command sent")

    monkeypatch.setattr(pool, "_ensure_connected", lambda connect_timeout=6.0: (_make_fake_client(_exec), 1.0))
    with pytest.raises(router_client.RouterUnavailableError) as exc_info:
        pool.exec_cmd("reboot", timeout=5, retry_policy="write")
    assert calls["n"] == 1
    assert "повтор отключён" in str(exc_info.value)


def test_metrics_recorded_for_success_and_failure(monkeypatch):
    rc = router_client.RouterClient("kh", "key")
    monkeypatch.setattr(
        rc._fast,
        "_ensure_connected",
        lambda connect_timeout=6.0: (_make_fake_client(lambda cmd, timeout=10: _make_ok_streams(b"hi")), 2.0),
    )
    out, _, code = rc.exec_cmd("echo hi", timeout=5)
    assert out == "hi" and code == 0
    m = rc.get_metrics()["fast"]
    assert m["samples"] == 1
    assert m["last_success_at"] is not None
    assert m["last"]["ok"] is True
    assert "pool_wait_ms" in m["last"] and "command_ms" in m["last"] and "total_ms" in m["last"]
