import json
import os
import sys
import paramiko

HOME_ADMIN_DIR = r"C:\Users\aidar\home-admin"
KNOWN_HOSTS_PATH = os.path.join(HOME_ADMIN_DIR, "router_known_hosts")
SSH_KEY_PATH = os.path.join(HOME_ADMIN_DIR, "router_ed25519")
DEVICES_FILE = os.path.join(HOME_ADMIN_DIR, "devices.json")


def _router_host():
    try:
        with open(DEVICES_FILE, "r", encoding="utf-8") as f:
            ip = (json.load(f).get("router", {}).get("ip") or "").strip()
            if ip:
                return ip
    except Exception:
        pass
    return "router.lan"


def run(cmd):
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
