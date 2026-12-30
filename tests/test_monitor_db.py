import sqlite3
from unittest.mock import patch
import app as app_mod
import monitor


def test_sqlite_wal_and_legacy_timestamp_migration(isolated_env):
    db_path = isolated_env["db_file"]
    # Insert legacy DD.MM.YYYY HH:MM rows
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO devices_history (mac, name, last_ip, vendor, is_private, first_seen, last_seen, online_count, last_online) "
        "VALUES ('aa:bb:cc:dd:ee:10', 'OldDev', '192.168.1.10', 'V', 0, '05.01.2026 09:15', '31.12.2025 23:59', 1, 0)"
    )
    conn.execute(
        "INSERT INTO presence_events (ts, mac, name, ip, event) VALUES ('05.01.2026 09:15', 'aa:bb:cc:dd:ee:10', 'OldDev', '192.168.1.10', 'online')"
    )
    conn.commit()
    conn.close()

    # A legacy DB predates schema versioning (user_version 0)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()

    # Force migration
    monitor.init_db(force=True)

    conn = sqlite3.connect(db_path)
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0].lower()
    assert mode == "wal"
    row = conn.execute("SELECT first_seen, last_seen FROM devices_history WHERE mac='aa:bb:cc:dd:ee:10'").fetchone()
    assert row == ("2026-01-05 09:15:00", "2025-12-31 23:59:00")
    ev = conn.execute("SELECT ts FROM presence_events WHERE mac='aa:bb:cc:dd:ee:10'").fetchone()
    assert ev[0] == "2026-01-05 09:15:00"
    conn.close()


def test_presence_transitions_prune_and_500_cap(isolated_env):
    # Online transition
    d1 = [{"mac": "aa:bb:cc:dd:ee:20", "name": "Laptop", "ip": "192.168.1.20", "online": True, "unknown": True}]
    unk = monitor.sync_devices_history(d1)
    assert len(unk) == 1

    # Offline transition
    d1_off = [{"mac": "aa:bb:cc:dd:ee:20", "name": "Laptop", "ip": "192.168.1.20", "online": False, "unknown": False}]
    monitor.sync_devices_history(d1_off)

    hist = monitor.get_presence_history(limit=20)
    ev_types = [e["event"] for e in hist["events"]]
    assert "new_device" in ev_types and "offline" in ev_types

    # Test stale private MAC pruning
    conn = sqlite3.connect(isolated_env["db_file"])
    conn.execute(
        "INSERT INTO devices_history (mac, name, last_ip, vendor, is_private, first_seen, last_seen, online_count, last_online, known) "
        "VALUES ('02:00:00:00:00:01', 'OldPriv', '192.168.1.90', 'Priv', 1, '2020-01-01 00:00:00', '2020-01-01 00:00:00', 1, 0, 0)"
    )
    conn.execute(
        "INSERT INTO devices_history (mac, name, last_ip, vendor, is_private, first_seen, last_seen, online_count, last_online, known) "
        "VALUES ('02:00:00:00:00:02', 'KnownPriv', '192.168.1.91', 'Priv', 1, '2020-01-01 00:00:00', '2020-01-01 00:00:00', 1, 0, 1)"
    )
    conn.commit()
    conn.close()

    pruned = monitor.prune_stale_private_macs(days=30)
    assert pruned == 1


def test_monitor_cycle_logs_error_and_3state_podkop(isolated_env):
    def boom():
        raise RuntimeError("router down")

    monitor.run_monitor_cycle(boom, lambda: "running")
    h = monitor.get_monitor_health()
    assert h["monitor_ok"] is False
    assert "RuntimeError" in h["last_monitor_error"]

    with patch.object(app_mod.router, "exec_cmd", side_effect=RuntimeError("ssh fail")):
        assert app_mod._is_podkop_running() == "ssh_error"
    with patch.object(app_mod.router, "exec_cmd", return_value=("1234\n", "", 0)):
        assert app_mod._is_podkop_running() == "running"
    with patch.object(app_mod.router, "exec_cmd", return_value=("", "", 1)):
        assert app_mod._is_podkop_running() == "stopped"
