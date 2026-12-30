import logging
import os
import threading
import paramiko

from common import BASE_DIR, load_devices_config

KNOWN_HOSTS_PATH = os.path.join(BASE_DIR, "router_known_hosts")
SSH_KEY_PATH = os.path.join(BASE_DIR, "router_ed25519")

logger = logging.getLogger("home_admin.ssh")


class RouterUnavailableError(RuntimeError):
    """Raised when the router cannot be reached or SSH fails."""


def _router_host() -> str:
    return (load_devices_config().get("router", {}).get("ip") or "").strip() or "router.lan"


class _SSHChannelPool:
    def __init__(self, name: str, known_hosts_path: str, key_path: str):
        self._name = name
        self._lock = threading.Lock()
        self._client = None
        self._known_hosts_path = known_hosts_path
        self._key_path = key_path

    def _ensure_connected(self):
        if self._client is not None:
            transport = self._client.get_transport()
            if transport is not None and transport.is_active():
                return self._client
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

        if not os.path.isfile(self._known_hosts_path):
            raise RouterUnavailableError("Отсутствует файл pinned SSH host keys (router_known_hosts)")
        if not os.path.isfile(self._key_path):
            raise RouterUnavailableError("Отсутствует SSH-ключ роутера (router_ed25519)")

        host = _router_host()
        pkey = paramiko.Ed25519Key.from_private_key_file(self._key_path)
        client = paramiko.SSHClient()
        client.load_host_keys(self._known_hosts_path)
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(
            host,
            username="root",
            pkey=pkey,
            timeout=6,
            banner_timeout=6,
            auth_timeout=6,
            look_for_keys=False,
            allow_agent=False,
        )
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(20)
        self._client = client
        return client

    def exec_cmd(self, cmd: str, timeout: int = 10):
        with self._lock:
            last_err = None
            for _ in range(2):
                try:
                    client = self._ensure_connected()
                    _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
                    out = stdout.read().decode("utf-8", errors="replace")
                    err = stderr.read().decode("utf-8", errors="replace")
                    code = stdout.channel.recv_exit_status()
                    return out, err, code
                except Exception as e:
                    last_err = e
                    try:
                        if self._client:
                            self._client.close()
                    except Exception:
                        pass
                    self._client = None
            logger.warning("SSH [%s] failed: %s", self._name, type(last_err).__name__)
            raise RouterUnavailableError(f"Роутер недоступен по SSH ({type(last_err).__name__})")

    def close(self):
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None


class RouterClient:
    """Two-pool SSH client: fast read-only pool + slow mutating/long-command pool."""

    def __init__(self, known_hosts_path: str = KNOWN_HOSTS_PATH, key_path: str = SSH_KEY_PATH):
        self._known_hosts_path = known_hosts_path
        self._key_path = key_path
        self._fast = _SSHChannelPool("fast", known_hosts_path, key_path)
        self._slow = _SSHChannelPool("slow", known_hosts_path, key_path)

    def exec_cmd(self, cmd: str, timeout: int = 10, slow: bool = False):
        pool = self._slow if slow else self._fast
        return pool.exec_cmd(cmd, timeout=timeout)

    def close(self):
        self._fast.close()
        self._slow.close()


router = RouterClient()
