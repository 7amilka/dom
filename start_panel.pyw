import atexit
import os
import subprocess
import sys
import traceback

from pathlib import Path

BASE_DIR = str(Path(__file__).resolve().parent)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import paths
from common import acquire_single_instance_mutex, setup_logging

PID_FILE = str(paths.PID_FILE)

logger = setup_logging()


def _pid_is_panel(pid: int) -> bool:
    """True only if PID belongs to a python/pythonw process running start_panel.pyw (guards PID reuse)."""
    try:
        res = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
                "if ($p) { Write-Output ($p.Name + '|' + $p.CommandLine) }",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        line = (res.stdout or "").strip()
        if "|" not in line:
            return False
        name, cmd = line.split("|", 1)
        return name.strip().lower() in ("python.exe", "pythonw.exe") and "start_panel.pyw" in cmd.lower()
    except Exception:
        return False


def _acquire_pid():
    if not acquire_single_instance_mutex():
        logger.info("Panel already running (single-instance mutex held); exiting duplicate instance.")
        sys.exit(0)
    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE, "r", encoding="utf-8") as _pf:
                old_pid = int(_pf.read().strip())
            if old_pid != os.getpid() and _pid_is_panel(old_pid):
                logger.info("Panel already running with PID %s; exiting duplicate instance.", old_pid)
                sys.exit(0)
        except Exception:
            pass
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    def _cleanup():
        try:
            if os.path.exists(PID_FILE):
                with open(PID_FILE, "r", encoding="utf-8") as _pf:
                    same = _pf.read().strip() == str(os.getpid())
                if same:
                    os.remove(PID_FILE)
        except Exception:
            pass

    atexit.register(_cleanup)


try:
    _acquire_pid()
    import auth
    auth.ensure_auth_initialized()
    from waitress import serve
    from app import app, start_background_services
    start_background_services()
    logger.info("Starting Home Admin panel on 0.0.0.0:8090 (PID=%s)", os.getpid())
    serve(app, host="0.0.0.0", port=8090, threads=12)
except SystemExit:
    raise
except Exception:
    logger.error("Fatal error in start_panel.pyw:\n%s", traceback.format_exc())
