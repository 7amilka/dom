import datetime
import hashlib
import io
import tarfile
from pathlib import Path
import pytest

from services import backup_store


def _make_valid_tar_gz(content: bytes = b"config router\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="etc/config/network")
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def test_two_runs_same_minute_create_distinct_verified_backups(tmp_path):
    now = datetime.datetime(2026, 12, 30, 12, 5, 10)
    r1 = backup_store.publish_backup(tmp_path, _make_valid_tar_gz(b"run1"), now=now)
    r2 = backup_store.publish_backup(tmp_path, _make_valid_tar_gz(b"run2"), now=now)
    assert r1["filename"] != r2["filename"]
    assert backup_store.V2_BACKUP_RE.match(r1["filename"])
    assert backup_store.V2_BACKUP_RE.match(r2["filename"])
    listed = backup_store.list_backups(tmp_path)
    assert len(listed) == 2
    assert all(item["status"] == "verified" and item["sha256_ok"] is True for item in listed)


def test_interrupted_tmp_write_reported_as_incomplete(tmp_path):
    tmp_file = tmp_path / ".ax3000t-config-2026-12-30_12-00-00_deadbeef.tar.gz.tmp"
    tmp_file.write_bytes(b"partial-bytes")
    listed = backup_store.list_backups(tmp_path)
    assert len(listed) == 1
    assert listed[0]["status"] == "incomplete"
    assert listed[0]["downloadable"] is False


def test_corrupt_archive_rejected_on_publish_and_flagged_on_list(tmp_path):
    with pytest.raises(tarfile.ReadError):
        backup_store.publish_backup(tmp_path, b"not-a-gzip-archive")
    # Publishing corrupt data must leave no published .tar.gz or .tmp behind
    assert list(tmp_path.glob("*.tar.gz*")) == []

    # If a corrupt archive exists on disk, list_backups marks it corrupt
    bad = tmp_path / "ax3000t-config-2026-12-30_12-00-00_11223344.tar.gz"
    bad.write_bytes(b"corrupted-garbage")
    listed = backup_store.list_backups(tmp_path)
    assert len(listed) == 1
    assert listed[0]["status"] == "corrupt"


def test_checksum_mismatch_marks_backup_corrupt(tmp_path):
    res = backup_store.publish_backup(tmp_path, _make_valid_tar_gz(b"good"))
    sha_file = Path(res["path"] + ".sha256")
    sha_file.write_text("0" * 64 + f"  {res['filename']}\n", encoding="utf-8")
    listed = backup_store.list_backups(tmp_path)
    assert listed[0]["status"] == "corrupt"
    assert listed[0]["sha256_ok"] is False


def test_rotation_preserves_last_good_backup(tmp_path):
    t0 = datetime.datetime(2026, 12, 30, 12, 0, 0)
    first = backup_store.publish_backup(tmp_path, _make_valid_tar_gz(b"first"), keep_count=1, now=t0)
    # Failing second publish must NOT delete the last good backup
    with pytest.raises(tarfile.ReadError):
        backup_store.publish_backup(tmp_path, b"broken", keep_count=1, now=t0)
    assert Path(first["path"]).is_file()

    # Valid second publish with keep_count=1 replaces first only after publishing
    t1 = datetime.datetime(2026, 12, 30, 12, 1, 0)
    second = backup_store.publish_backup(tmp_path, _make_valid_tar_gz(b"second"), keep_count=1, now=t1)
    assert Path(second["path"]).is_file()
    remaining = [p for p in tmp_path.glob("*.tar.gz")]
    assert len(remaining) == 1


def test_legacy_format_compatibility(tmp_path):
    data = _make_valid_tar_gz(b"legacy-data")
    fname = "ax3000t-config-2026-12-28_10-22.tar.gz"
    fpath = tmp_path / fname
    fpath.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    (tmp_path / (fname + ".sha256")).write_text(f"{sha}  {fname}\n", encoding="utf-8")

    listed = backup_store.list_backups(tmp_path)
    assert len(listed) == 1
    assert listed[0]["name"] == fname
    assert listed[0]["status"] == "legacy"
    assert listed[0]["sha256_ok"] is True
    assert listed[0]["downloadable"] is True
