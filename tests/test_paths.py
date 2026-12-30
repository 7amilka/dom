import re

import paths


def test_clean_dir_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("HOME_ADMIN_DATA_DIR", raising=False)
    monkeypatch.delenv("HOME_ADMIN_AX3000T_DIR", raising=False)
    proj = tmp_path / "home-admin"
    proj.mkdir()
    p = paths.build_paths(project_dir=proj)
    assert p["PROJECT_DIR"] == proj.resolve()
    assert p["DATA_DIR"] == proj.resolve()
    assert p["HISTORY_DB"] == proj.resolve() / "history.db"
    assert p["DEVICES_FILE"] == proj.resolve() / "devices.json"
    assert p["TEMPLATES_DIR"] == proj.resolve() / "templates"


def test_env_home_admin_data_dir_override(tmp_path, monkeypatch):
    custom_data = tmp_path / "custom_data"
    monkeypatch.setenv("HOME_ADMIN_DATA_DIR", str(custom_data))
    p = paths.build_paths(project_dir=tmp_path / "repo")
    assert p["DATA_DIR"] == custom_data.resolve()
    assert p["AUTH_FILE"] == custom_data.resolve() / "auth.json"
    assert p["LOG_FILE"] == custom_data.resolve() / "server.log"
    assert p["PID_FILE"] == custom_data.resolve() / "panel.pid"


def test_spaces_and_unicode_paths(tmp_path, monkeypatch):
    unicode_dir = tmp_path / "Мой Дом данные (тест)"
    unicode_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME_ADMIN_DATA_DIR", str(unicode_dir))
    p = paths.build_paths(project_dir=tmp_path / "проект админки")
    assert p["DATA_DIR"] == unicode_dir.resolve()
    assert p["HISTORY_DB"].parent == unicode_dir.resolve()
    assert "Мой Дом" in str(p["DEVICES_FILE"])


def test_ax3000t_dir_fallback_and_local_preference(tmp_path, monkeypatch):
    monkeypatch.delenv("HOME_ADMIN_AX3000T_DIR", raising=False)
    proj = tmp_path / "home-admin"
    proj.mkdir()
    # Without local ax3000t, falls back to sibling parent/ax3000t
    p1 = paths.build_paths(project_dir=proj)
    assert p1["AX3000T_DIR"] == (tmp_path / "ax3000t").resolve()
    assert p1["BACKUP_SCRIPT"] == (tmp_path / "ax3000t" / "backup_router.py").resolve()

    # When local project/ax3000t exists, prefers it
    local_ax = proj / "ax3000t"
    local_ax.mkdir()
    p2 = paths.build_paths(project_dir=proj)
    assert p2["AX3000T_DIR"] == local_ax.resolve()

    # Explicit env override wins over both
    env_ax = tmp_path / "override_ax"
    monkeypatch.setenv("HOME_ADMIN_AX3000T_DIR", str(env_ax))
    p3 = paths.build_paths(project_dir=proj)
    assert p3["AX3000T_DIR"] == env_ax.resolve()


def test_no_hardcoded_user_home_path_in_codebase():
    pattern = re.compile(r"C:\\Users\\aidar\\(home-admin|ax3000t)", re.IGNORECASE)
    roots = [
        paths.PROJECT_DIR,
        paths.PROJECT_DIR / "services",
        paths.PROJECT_DIR / "tests",
    ]
    checked = 0
    for root in roots:
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix not in (".py", ".pyw", ".cmd"):
                continue
            if entry.name == "test_paths.py":
                continue
            text = entry.read_text(encoding="utf-8", errors="replace")
            assert not pattern.search(text), f"Hardcoded user path found in {entry}"
            checked += 1
    assert checked >= 10
