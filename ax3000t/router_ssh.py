import json
import os
import sys
from pathlib import Path
import paramiko


def _locate_home_admin_dir() -> Path:
    env_dir = (os.environ.get("HOME_ADMIN_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    here = Path(__file__).resolve().parent
    if (here.parent / "paths.py").is_file():
        return here.parent
    sibling = here.parent / "home-admin"
    if (sibling / "paths.py").is_file():
        return sibling
    return here.parent


HOME_ADMIN_DIR = _locate_home_admin_dir()
if str(HOME_ADMIN_DIR) not in sys.path:
    sys.path.insert(0, str(HOME_ADMIN_DIR))

import paths

KNOWN_HOSTS_PATH = str(paths.ROUTER_KNOWN_HOSTS_FILE)
SSH_KEY_PATH = str(paths.ROUTER_KEY_FILE)
DEVICES_FILE = str(paths.DEVICES_FILE)


def _router_host() -> str:
    try:
        with open(DEVICES_FILE, "r", encoding="utf-8") as f:
            ip = (json.load(f).get("router", {}).get("ip") or "").strip()
            if ip:
                return ip
    except Exception:
        pass
    return "router.lan"


def run(cmd: str) -> None:
    pkey = paramiko.Ed25519Key.from_private_key_file(SSH_KEY_PATH)
    c = paramiko.SSHClient()
    c.load_host_keys(KNOWN_HOSTS_PATH)
    c.set_missing_host_key_policy(paramiko.RejectPolicy())
    c.connect(_router_host(), username="root", pkey=pkey, timeout=8, look_for_keys=False, allow_agent=False)
    try:
        _, out, err = c.exec_command(cmd)
        sys.stdout.write(out.read().decode(errors="replace"))
        sys.stdout.write(err.read().decode(errors="replace"))
    finally:
        c.close()


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "uname -a")
