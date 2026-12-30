import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import tempfile

BASE_DIR = r"C:\Users\aidar\home-admin"
LOG_FILE = os.path.join(BASE_DIR, "server.log")
DEVICES_FILE = os.path.join(BASE_DIR, "devices.json")

_DEFAULT_DEVICES = {
    # Placeholders only: real addresses live in devices.json (not stored in source code).
    "router": {"ip": "", "name": "AX3000T", "domain": "router.lan"},
    "isp_gateway": {"ip": "", "label": "Шлюз провайдера"},
    "pc": {"ip": "", "mac": "", "name": "PC"},
    "jarvis": {"ips": [], "http_port": 8080, "adb_port": 5555, "domain": "jarvis.lan"},
    "printer": {"ip": "", "domain": "printer.lan", "name": "Принтер Pantum"},
    "obmen": {"host": "127.0.0.1", "port": 445, "unc": "\\\\laptop.lan\\\\obmen", "url": "smb://laptop.lan/obmen"},
    "lg": {"ips": [], "mac": "", "domain": "lg.lan"},
    "samsung": {"ips": [], "mac": "", "domain": "samsung.lan", "model": "UE40H6410 (H-series)"},
}


class SecretMaskFilter(logging.Filter):
    _PATTERNS = [
        (re.compile(r"(bot)(\d{6,12}:[A-Za-z0-9_-]{20,})"), r"\1[REDACTED]"),
        (re.compile(r"(home_admin_session=)[^;\s]+"), r"\1[REDACTED]"),
        (re.compile(r'("?(?:password|session_secret|bot_token|lg_client_key|samsung_token|samsung_session_id)"?\s*[:=]\s*"?)([^",\s}]+)'), r"\1[REDACTED]"),
    ]

    @classmethod
    def mask(cls, text: str) -> str:
        for pat, repl in cls._PATTERNS:
            text = pat.sub(repl, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            masked = self.mask(msg)
            if masked != msg:
                record.msg = masked
                record.args = ()
            # Mask tracebacks too: Formatter uses cached record.exc_text when present.
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = self.mask(record.exc_text)
            if getattr(record, "stack_info", None):
                record.stack_info = self.mask(record.stack_info)
        except Exception:
            pass
        return True


def setup_logging(log_file: str = LOG_FILE) -> logging.Logger:
    logger = logging.getLogger("home_admin")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    handler = RotatingFileHandler(
        log_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    handler.addFilter(SecretMaskFilter())
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def write_json_atomic(path: str, data, indent: int = 2) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def load_devices_config(path: str = None) -> dict:
    cfg_path = path or DEVICES_FILE
    cfg = json.loads(json.dumps(_DEFAULT_DEVICES))
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
        except Exception:
            pass
    return cfg


_mutex_handles = []


def acquire_single_instance_mutex(name: str = "Local\\HomeAdminPanel_SingleInstance") -> bool:
    """Windows named mutex: returns False if another panel instance holds it; fail-safe True on error."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _mutex_handles.append(handle)  # keep handle alive for process lifetime
        return True
    except Exception:
        return True
