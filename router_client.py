from collections import deque
import logging
import os
import threading
import time
import paramiko

import paths
from common import load_devices_config

KNOWN_HOSTS_PATH = str(paths.ROUTER_KNOWN_HOSTS_FILE)
SSH_KEY_PATH = str(paths.ROUTER_KEY_FILE)

logger = logging.getLogger("home_admin.ssh")

RETRYABLE_POLICIES = {"read", "idempotent"}
VALID_POLICIES = {"read", "idempotent", "write", "none"}


class RouterUnavailableError(RuntimeError):
    """Raised when the router cannot be reached or SSH fails."""


def _router_host() -> str:
    return (load_devices_config().get("router", {}).get("ip") or "").strip() or "router.lan"


class _SSHChannelPool:
    def __init__(self, name: str, known_hosts_path: str, key_path: str):
        self._name = name
        self._lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._client = None
        self._known_hosts_path = known_hosts_path
        self._key_path = key_path
        self._metrics = deque(maxlen=50)
        self._reconnect_count = 0
        self._last_success_at = None

    def _record_metric(
        self,
        pool_wait_ms: float,
        connect_ms: float,
        command_ms: float,
        total_ms: float,
        ok: bool,
    ) -> None:
        now = time.time()
        with self._metrics_lock:
            self._metrics.append({
                "pool_wait_ms": round(pool_wait_ms, 2),
                "connect_ms": round(connect_ms, 2),
                "command_ms": round(command_ms, 2),
                "total_ms": round(total_ms, 2),
                "ok": ok,
                "ts": round(now, 3),
            })
            if ok:
                self._last_success_at = round(now, 3)

    def get_metrics(self) -> dict:
        with self._metrics_lock:
            samples = list(self._metrics)
            reconnect_count = self._reconnect_count
            last_success_at = self._last_success_at
        recent = samples[-10:]
        avg_total = round(sum(s["total_ms"] for s in recent) / len(recent), 2) if recent else 0.0
        return {
            "pool": self._name,
            "samples": len(samples),
            "reconnect_count": reconnect_count,
            "last_success_at": last_success_at,
            "avg_total_ms": avg_total,
            "last": samples[-1] if samples else None,
        }

    def _drop_client(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _ensure_connected(self, connect_timeout: float = 6.0):
        if self._client is not None:
            transport = self._client.get_transport()
            if transport is not None and transport.is_active():
                return self._client, 0.0
            self._drop_client()
            with self._metrics_lock:
                self._reconnect_count += 1

        if not os.path.isfile(self._known_hosts_path):
            raise RouterUnavailableError("Отсутствует файл pinned SSH host keys (router_known_hosts)")
        if not os.path.isfile(self._key_path):
            raise RouterUnavailableError("Отсутствует SSH-ключ роутера (router_ed25519)")

        t0 = time.monotonic()
        host = _router_host()
        pkey = paramiko.Ed25519Key.from_private_key_file(self._key_path)
        client = paramiko.SSHClient()
        client.load_host_keys(self._known_hosts_path)
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        eff_to = max(0.5, min(6.0, float(connect_timeout)))
        client.connect(
            host,
            username="root",
            pkey=pkey,
            timeout=eff_to,
            banner_timeout=eff_to,
            auth_timeout=eff_to,
            look_for_keys=False,
            allow_agent=False,
        )
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(20)
        self._client = client
        return client, (time.monotonic() - t0) * 1000.0

    def exec_cmd(
        self,
        cmd: str,
        timeout: int = 10,
        retry_policy: str = "read",
        deadline: float | None = None,
    ):
        policy = (retry_policy or "read").strip().lower()
        if policy not in VALID_POLICIES:
            raise ValueError(f"Unsupported retry_policy: {retry_policy}")

        t_start = time.monotonic()
        overall_budget = float(deadline) if deadline is not None else max(float(timeout) + 6.0, 1.0)
        t_deadline = t_start + overall_budget

        lock_wait_budget = max(0.0, t_deadline - time.monotonic())
        if not self._lock.acquire(timeout=lock_wait_budget):
            total_ms = (time.monotonic() - t_start) * 1000.0
            self._record_metric(total_ms, 0.0, 0.0, total_ms, False)
            raise RouterUnavailableError("Таймаут ожидания SSH-пула")

        pool_wait_ms = (time.monotonic() - t_start) * 1000.0
        connect_ms_total = 0.0
        command_ms_total = 0.0
        try:
            max_attempts = 2 if policy in RETRYABLE_POLICIES else 1
            last_err = None
            sent_and_failed = False

            for attempt in range(max_attempts):
                remaining = t_deadline - time.monotonic()
                if remaining <= 0:
                    last_err = TimeoutError("SSH overall deadline exceeded")
                    break

                sent = False
                try:
                    client, c_ms = self._ensure_connected(connect_timeout=remaining)
                    connect_ms_total += c_ms

                    remaining = t_deadline - time.monotonic()
                    if remaining <= 0:
                        last_err = TimeoutError("SSH overall deadline exceeded before exec")
                        break

                    cmd_to = max(0.5, min(float(timeout), remaining))
                    t_cmd = time.monotonic()
                    sent = True
                    _, stdout, stderr = client.exec_command(cmd, timeout=cmd_to)
                    out = stdout.read().decode("utf-8", errors="replace")
                    err = stderr.read().decode("utf-8", errors="replace")
                    code = stdout.channel.recv_exit_status()
                    command_ms_total += (time.monotonic() - t_cmd) * 1000.0

                    total_ms = (time.monotonic() - t_start) * 1000.0
                    self._record_metric(pool_wait_ms, connect_ms_total, command_ms_total, total_ms, True)
                    return out, err, code
                except Exception as e:
                    last_err = e
                    self._drop_client()
                    if sent and policy not in RETRYABLE_POLICIES:
                        sent_and_failed = True
                        break
                    if attempt + 1 < max_attempts:
                        with self._metrics_lock:
                            self._reconnect_count += 1

            total_ms = (time.monotonic() - t_start) * 1000.0
            self._record_metric(pool_wait_ms, connect_ms_total, command_ms_total, total_ms, False)
            logger.warning("SSH [%s] failed (policy=%s): %s", self._name, policy, type(last_err).__name__)
            if sent_and_failed:
                raise RouterUnavailableError(
                    f"Соединение разорвано после отправки команды ({type(last_err).__name__}); повтор отключён"
                )
            raise RouterUnavailableError(f"Роутер недоступен по SSH ({type(last_err).__name__})")
        finally:
            self._lock.release()

    def close(self):
        with self._lock:
            self._drop_client()


class RouterClient:
    """Two-pool SSH client: fast read-only pool + slow mutating/long-command pool."""

    def __init__(self, known_hosts_path: str = KNOWN_HOSTS_PATH, key_path: str = SSH_KEY_PATH):
        self._known_hosts_path = known_hosts_path
        self._key_path = key_path
        self._fast = _SSHChannelPool("fast", known_hosts_path, key_path)
        self._slow = _SSHChannelPool("slow", known_hosts_path, key_path)

    def exec_cmd(
        self,
        cmd: str,
        timeout: int = 10,
        slow: bool = False,
        retry_policy: str = "read",
        deadline: float | None = None,
    ):
        pool = self._slow if slow else self._fast
        return pool.exec_cmd(cmd, timeout=timeout, retry_policy=retry_policy, deadline=deadline)

    def get_metrics(self) -> dict:
        return {
            "fast": self._fast.get_metrics(),
            "slow": self._slow.get_metrics(),
        }

    def close(self):
        self._fast.close()
        self._slow.close()


router = RouterClient()
