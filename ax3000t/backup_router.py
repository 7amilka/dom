import datetime
import glob
import hashlib
import io
import json
import os
import sys
import tarfile
import paramiko

BASE_DIR = r"C:\Users\aidar\ax3000t"
HOME_ADMIN_DIR = r"C:\Users\aidar\home-admin"
KNOWN_HOSTS_PATH = os.path.join(HOME_ADMIN_DIR, "router_known_hosts")
SSH_KEY_PATH = os.path.join(HOME_ADMIN_DIR, "router_ed25519")
DEVICES_FILE = os.path.join(HOME_ADMIN_DIR, "devices.json")
BACKUP_DIR = os.path.join(BASE_DIR, "backups", "auto")
LOG_FILE = os.path.join(BACKUP_DIR, "backup.log")
KEEP_COUNT = 12


def log(msg):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def get_router_host():
    try:
        with open(DEVICES_FILE, "r", encoding="utf-8") as f:
            ip = (json.load(f).get("router", {}).get("ip") or "").strip()
            if ip:
                return ip
    except Exception:
        pass
    return "router.lan"


def main():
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

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        members = tf.getnames()
        if not members:
            raise RuntimeError("Empty tar.gz archive")

    fname = datetime.datetime.now().strftime("ax3000t-config-%Y-%m-%d_%H-%M.tar.gz")
    fpath = os.path.join(BACKUP_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)

    sha256_hex = hashlib.sha256(data).hexdigest()
    with open(fpath + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{sha256_hex}  {fname}\n")

    files = sorted(glob.glob(os.path.join(BACKUP_DIR, "ax3000t-config-*.tar.gz")), key=os.path.getmtime, reverse=True)
    removed = 0
    for old in files[KEEP_COUNT:]:
        try:
            os.remove(old)
            if os.path.exists(old + ".sha256"):
                os.remove(old + ".sha256")
            removed += 1
        except OSError:
            pass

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
