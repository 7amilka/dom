import datetime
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
from services.backup_store import publish_backup

KNOWN_HOSTS_PATH = str(paths.ROUTER_KNOWN_HOSTS_FILE)
SSH_KEY_PATH = str(paths.ROUTER_KEY_FILE)
DEVICES_FILE = str(paths.DEVICES_FILE)
BACKUP_DIR = str(paths.BACKUPS_DIR)
LOG_FILE = os.path.join(BACKUP_DIR, "backup.log")
KEEP_COUNT = 12


def log(msg: str) -> None:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def get_router_host() -> str:
    try:
        with open(DEVICES_FILE, "r", encoding="utf-8") as f:
            ip = (json.load(f).get("router", {}).get("ip") or "").strip()
            if ip:
                return ip
    except Exception:
        pass
    return "router.lan"


def main() -> None:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    if not os.path.isfile(KNOWN_HOSTS_PATH):
        raise RuntimeError(f"Pinned SSH host key file missing: {KNOWN_HOSTS_PATH}")
    if not os.path.isfile(SSH_KEY_PATH):
        raise RuntimeError(f"Router SSH private key missing: {SSH_KEY_PATH}")

    pkey = paramiko.Ed25519Key.from_private_key_file(SSH_KEY_PATH)
    c = paramiko.SSHClient()
    c.load_host_keys(KNOWN_HOSTS_PATH)
    c.set_missing_host_key_policy(paramiko.RejectPolicy())
    c.connect(get_router_host(), username="root", pkey=pkey, timeout=10, look_for_keys=False, allow_agent=False)
    try:
        _, out, err = c.exec_command("sysupgrade -b -", timeout=60)
        data = out.read()
        err_txt = err.read().decode(errors="replace").strip()
        exit_status = out.channel.recv_exit_status()
    finally:
        c.close()

    if exit_status != 0 or len(data) < 512:
        msg = f"ERROR: sysupgrade failed (exit={exit_status}, bytes={len(data)}): {err_txt}"
        log(msg)
        print(msg)
        sys.exit(1)

    res = publish_backup(BACKUP_DIR, data, keep_count=KEEP_COUNT)
    fname = res["filename"]
    members = res["members"]
    sha256_hex = res["sha256"]
    removed = res["rotated"]

    msg = f"OK: {fname} ({len(data)} bytes, {len(members)} files, sha256={sha256_hex[:12]}..., rotated={removed})"
    log(msg)
    print(msg)
    key_files = [m for m in members if any(k in m for k in ("dhcp", "wireless", "podkop", "adblock", "nftables", "firewall", "network"))]
    print("KEY_FILES:", ", ".join(sorted(key_files)[:15]))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        print(f"ERROR: {e}")
        sys.exit(1)
