"""Atomic backup storage, locking, verification, and rotation."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import tarfile
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

V2_BACKUP_RE = re.compile(
    r"^ax3000t-config-\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-fA-F]{8}\.tar\.gz$"
)
LEGACY_BACKUP_RE = re.compile(
    r"^ax3000t-config-\d{4}-\d{2}-\d{2}_\d{2}-\d{2}\.tar\.gz$"
)
SAFE_ARCHIVE_RE = re.compile(r"^[a-zA-Z0-9._-]+\.tar\.gz$")
LOCK_FILENAME = ".backup.lock"


class BackupLockError(RuntimeError):
    """Raised when the inter-process backup lock cannot be acquired."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class BackupLock:
    """Inter-process file lock (.backup.lock) with stale-lock recovery."""

    def __init__(self, backup_dir: str | os.PathLike, timeout_sec: float = 15.0, stale_sec: float = 300.0):
        self.backup_dir = Path(backup_dir)
        self.lock_path = self.backup_dir / LOCK_FILENAME
        self.timeout_sec = timeout_sec
        self.stale_sec = stale_sec
        self._fp = None

    def _try_lock(self, fp) -> bool:
        try:
            if os.name == "nt":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _is_stale(self) -> bool:
        if not self.lock_path.exists():
            return False
        try:
            age = time.time() - self.lock_path.stat().st_mtime
            if age < self.stale_sec:
                return False
            try:
                content = self.lock_path.read_text(encoding="utf-8", errors="replace").strip()
                pid = int(content.splitlines()[0].split("=")[-1].strip())
                if _pid_alive(pid):
                    return False
            except Exception:
                pass
            return True
        except OSError:
            return False

    def acquire(self) -> "BackupLock":
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.0, self.timeout_sec)
        while True:
            fp = open(self.lock_path, "a+b")
            if self._try_lock(fp):
                fp.seek(0)
                fp.truncate()
                fp.write(f"pid={os.getpid()}\nts={int(time.time())}\n".encode("utf-8"))
                fp.flush()
                self._fp = fp
                return self
            fp.close()
            if self._is_stale():
                try:
                    self.lock_path.unlink()
                    continue
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                raise BackupLockError(f"Backup lock busy: {self.lock_path}")
            time.sleep(0.1)

    def release(self) -> None:
        fp = self._fp
        self._fp = None
        if fp is None:
            return
        try:
            if os.name == "nt":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fp.close()
            except OSError:
                pass

    def __enter__(self) -> "BackupLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _write_bytes_fsync(path: Path, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _write_text_fsync(path: Path, text: str) -> None:
    _write_bytes_fsync(path, text.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _validate_tar_gz(path: Path) -> list[str]:
    with tarfile.open(path, mode="r:gz") as tf:
        members = tf.getnames()
        if not members:
            raise ValueError("Empty tar.gz archive")
        return members


def generate_backup_name(now: datetime.datetime | None = None) -> str:
    dt = now or datetime.datetime.now()
    suffix = secrets.token_hex(4)
    return f"ax3000t-config-{dt.strftime('%Y-%m-%d_%H-%M-%S')}_{suffix}.tar.gz"


def inspect_backup(fpath: str | os.PathLike) -> dict:
    p = Path(fpath)
    fname = p.name
    st = p.stat()
    size_kb = round(st.st_size / 1024, 1)
    mtime_str = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")

    # Detect interrupted temporary backup files
    if fname.endswith(".tmp"):
        return {
            "name": fname,
            "size_kb": size_kb,
            "mtime": mtime_str,
            "ts": st.st_mtime,
            "sha256": None,
            "sha256_ok": False,
            "status": "incomplete",
            "format_version": 2,
            "file_count": None,
            "downloadable": False,
        }

    meta_path = Path(str(p) + ".meta.json")
    sha_path = Path(str(p) + ".sha256")
    meta = None
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = None

    # Validate archive readability
    file_count = None
    tar_ok = True
    try:
        members = _validate_tar_gz(p)
        file_count = len(members)
    except Exception:
        tar_ok = False

    sha_short = None
    sha_ok = None
    if sha_path.is_file():
        try:
            expected = (sha_path.read_text(encoding="utf-8").strip().split() or [""])[0].lower()
            actual = _sha256_file(p)
            sha_short = actual[:12]
            sha_ok = bool(expected) and (actual == expected)
        except Exception:
            sha_short = None
            sha_ok = False

    is_legacy_name = bool(LEGACY_BACKUP_RE.match(fname))
    is_v2_name = bool(V2_BACKUP_RE.match(fname))
    meta_valid_v2 = isinstance(meta, dict) and meta.get("format_version", 1) >= 2 and meta.get("status") != "incomplete"
    fmt_ver = 2 if (meta_valid_v2 or is_v2_name) else 1

    if not tar_ok or sha_ok is False:
        status = "corrupt"
    elif isinstance(meta, dict) and meta.get("status") == "incomplete":
        status = "incomplete"
    elif is_v2_name:
        # For v2 backups, .tar.gz + valid .sha256 + valid .meta.json passport are all required
        status = "verified" if (sha_ok is True and meta_valid_v2) else "incomplete"
    elif is_legacy_name:
        status = "legacy"
    elif sha_ok is True:
        status = "verified"
    else:
        status = "unverified"

    return {
        "name": fname,
        "size_kb": size_kb,
        "size_bytes": st.st_size,
        "mtime": mtime_str,
        "ts": st.st_mtime,
        "sha256": sha_short,
        "sha256_ok": sha_ok,
        "status": status,
        "format_version": fmt_ver,
        "file_count": file_count if file_count is not None else (meta.get("file_count") if isinstance(meta, dict) else None),
        "downloadable": bool(SAFE_ARCHIVE_RE.match(fname) and status not in ("incomplete", "corrupt")),
        "passport": {
            "format_version": fmt_ver,
            "created_at": (meta.get("created_at") if isinstance(meta, dict) else None) or mtime_str,
            "size_bytes": st.st_size,
            "file_count": file_count if file_count is not None else (meta.get("file_count") if isinstance(meta, dict) else None),
            "sha256": (meta.get("sha256") if isinstance(meta, dict) else None) or sha_short,
            "verified_at": (meta.get("verified_at") if isinstance(meta, dict) else None) or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "router_model": (meta.get("router_model") if isinstance(meta, dict) else None) or "Xiaomi AX3000T",
            "openwrt_version": (meta.get("openwrt_version") if isinstance(meta, dict) else None) or "",
            "verification_note": "Проверена целостность архива и SHA-256 (живое восстановление на роутер не выполнялось)",
        },
    }


def list_backups(backup_dir: str | os.PathLike, include_incomplete: bool = True) -> list[dict]:
    d = Path(backup_dir)
    if not d.is_dir():
        return []
    items = []
    for entry in d.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        if name.endswith(".tar.gz"):
            items.append(inspect_backup(entry))
        elif include_incomplete and name.endswith(".tar.gz.tmp"):
            items.append(inspect_backup(entry))
    items.sort(key=lambda x: (x["ts"], x["name"]), reverse=True)
    return items


def rotate_backups(backup_dir: str | os.PathLike, keep_count: int = 12) -> int:
    d = Path(backup_dir)
    if not d.is_dir():
        return 0
    keep = max(1, int(keep_count))
    all_archives = sorted(
        [p for p in d.iterdir() if p.is_file() and p.name.endswith(".tar.gz")],
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    # Identify valid/good backups so we never delete the last good backup
    good = []
    bad = []
    for p in all_archives:
        info = inspect_backup(p)
        if info["status"] in ("verified", "legacy", "unverified"):
            good.append(p)
        else:
            bad.append(p)

    to_delete = good[keep:]
    # Only delete excess good backups if we keep at least 1 good backup
    if len(good) <= 1:
        to_delete = []

    removed = 0
    for old in to_delete:
        try:
            old.unlink()
            for suffix in (".sha256", ".meta.json"):
                side = Path(str(old) + suffix)
                if side.exists():
                    side.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def publish_backup(
    backup_dir: str | os.PathLike,
    data: bytes,
    keep_count: int = 12,
    now: datetime.datetime | None = None,
    lock_timeout_sec: float = 15.0,
    router_model: str = "Xiaomi AX3000T",
    openwrt_version: str = "",
) -> dict:
    """Atomically write, verify, publish, and rotate a router backup archive."""
    d = Path(backup_dir)
    d.mkdir(parents=True, exist_ok=True)
    dt = now or datetime.datetime.now()

    with BackupLock(d, timeout_sec=lock_timeout_sec):
        fname = generate_backup_name(dt)
        final_tar = d / fname
        final_sha = Path(str(final_tar) + ".sha256")
        final_meta = Path(str(final_tar) + ".meta.json")

        tmp_tar = d / f".{fname}.tmp"
        tmp_sha = d / f".{fname}.sha256.tmp"
        tmp_meta = d / f".{fname}.meta.json.tmp"

        try:
            _write_bytes_fsync(tmp_tar, data)
            members = _validate_tar_gz(tmp_tar)
            sha256_hex = _sha256_file(tmp_tar)

            _write_text_fsync(tmp_sha, f"{sha256_hex}  {fname}\n")
            now_str = dt.strftime("%Y-%m-%d %H:%M:%S")
            meta = {
                "format_version": 2,
                "status": "verified",
                "filename": fname,
                "sha256": sha256_hex,
                "size_bytes": len(data),
                "file_count": len(members),
                "created_at": now_str,
                "verified_at": now_str,
                "router_model": router_model,
                "openwrt_version": openwrt_version,
                "verification_note": "Проверена целостность архива и SHA-256 (живое восстановление на роутер не выполнялось)",
            }
            _write_text_fsync(tmp_meta, json.dumps(meta, indent=2, ensure_ascii=False))

            # Atomically publish archive and sidecars
            os.replace(tmp_tar, final_tar)
            os.replace(tmp_sha, final_sha)
            os.replace(tmp_meta, final_meta)
        except Exception:
            for p in (tmp_tar, tmp_sha, tmp_meta):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            raise

        # Rotate ONLY after the new backup has been atomically published
        rotated = rotate_backups(d, keep_count=keep_count)

        return {
            "filename": fname,
            "path": str(final_tar),
            "size_bytes": len(data),
            "file_count": len(members),
            "members": members,
            "sha256": sha256_hex,
            "rotated": rotated,
            "status": "verified",
            "format_version": 2,
        }


def get_backup_passport(backup_dir: str | os.PathLike, filename: str) -> dict | None:
    safe = os.path.basename(filename)
    if safe != filename or not SAFE_ARCHIVE_RE.match(safe):
        return None
    full = Path(backup_dir) / safe
    if not full.is_file():
        return None
    info = inspect_backup(full)
    return {
        "name": info["name"],
        "status": info["status"],
        "sha256_ok": info["sha256_ok"],
        "passport": info.get("passport") or {},
    }
