"""Zero-I/O Home Pulse summary aggregator (Release v1.4)."""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path
from typing import Any

import paths
from services import backup_store


def _inspect_backups_lightweight(backup_dir: str | os.PathLike | None = None) -> dict[str, Any]:
    """Read-only lightweight backup health check using ONLY directory listing and .meta.json (ZERO SHA-256 I/O)."""
    bdir = Path(backup_dir or paths.BACKUPS_DIR)
    if not bdir.is_dir():
        return {"state": "unknown", "age_seconds": None, "label": "Нет данных", "detail": "Каталог бэкапов не найден"}

    archives: list[tuple[float, Path]] = []
    try:
        for entry in bdir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name.endswith(".tar.gz") or name.endswith(".tar.gz.tmp"):
                try:
                    archives.append((entry.stat().st_mtime, entry))
                except OSError:
                    continue
    except OSError:
        return {"state": "unknown", "age_seconds": None, "label": "Ошибка чтения", "detail": "Не удалось прочитать каталог бэкапов"}

    if not archives:
        return {"state": "degraded", "age_seconds": None, "label": "Нет копий", "detail": "Резервных копий роутера пока нет"}

    archives.sort(key=lambda x: x[0], reverse=True)
    latest_mtime, latest_path = archives[0]
    age_sec = max(0, int(time.time() - latest_mtime))
    fname = latest_path.name

    # Check completeness without hashing the archive
    if fname.endswith(".tmp"):
        return {
            "state": "degraded",
            "age_seconds": age_sec,
            "label": "Не завершён",
            "detail": f"Последний бэкап ({fname}) не завершён",
            "incomplete": True,
        }

    is_v2 = bool(backup_store.V2_BACKUP_RE.match(fname))
    sha_exists = Path(str(latest_path) + ".sha256").is_file()
    meta_path = Path(str(latest_path) + ".meta.json")
    meta = None
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = None

    if isinstance(meta, dict) and (meta.get("complete") is False or meta.get("status") == "incomplete"):
        return {
            "state": "degraded",
            "age_seconds": age_sec,
            "label": "Не завершён",
            "detail": f"Последний бэкап ({fname}) не завершён",
            "incomplete": True,
        }
    if is_v2:
        meta_ok = isinstance(meta, dict) and meta.get("format_version", 1) >= 2 and meta.get("status") != "incomplete" and meta.get("complete") is not False
        if not sha_exists or not meta_ok:
            return {
                "state": "degraded",
                "age_seconds": age_sec,
                "label": "Не завершён",
                "detail": f"Последний бэкап v2 ({fname}) без полного паспорта/SHA-256",
                "incomplete": True,
            }

    days = age_sec // 86400
    if days > 14:
        return {
            "state": "degraded",
            "age_seconds": age_sec,
            "label": f"{days} дн. назад",
            "detail": f"Последняя копия старше 14 дней ({fname})",
        }
    lbl = "Сегодня" if days == 0 else (f"{days} дн. назад")
    return {
        "state": "ok",
        "age_seconds": age_sec,
        "label": lbl,
        "detail": f"Последняя копия: {fname}",
    }


def build_home_summary(
    snapshots_mgr: Any,
    monitor_mod: Any,
    backup_dir: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """Build Home Pulse summary strictly from cached snapshots, monitor state, SQLite, and lightweight file metadata.
    Never triggers SSH, ping, or SHA-256 recalculation.
    """
    now_ts = time.time()
    updated_at = datetime.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    health = monitor_mod.get_monitor_health()
    subs = health.get("subsystems") or {}

    stats_snap = snapshots_mgr.peek("router_stats") if hasattr(snapshots_mgr, "peek") else None
    dev_snap = snapshots_mgr.peek("devices") if hasattr(snapshots_mgr, "peek") else None
    svc_snap = snapshots_mgr.peek("services") if hasattr(snapshots_mgr, "peek") else None

    components: dict[str, dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []

    # 1. Router
    r_sub = subs.get("devices") or {}
    if stats_snap is not None:
        r_age = int(round(stats_snap["sample_age_seconds"]))
        if isinstance(stats_snap.get("data"), dict) and stats_snap["data"].get("error"):
            r_state = "offline"
            r_label = "Нет связи"
            r_detail = str(stats_snap["data"].get("error"))
        elif stats_snap["stale"]:
            r_state = "degraded"
            r_label = f"Устарело ({r_age} с)"
            r_detail = stats_snap.get("last_error") or "Снимок метрик роутера устарел"
        else:
            r_state = "ok"
            r_label = "Онлайн"
            cpu = stats_snap["data"].get("cpu_pct") if isinstance(stats_snap["data"], dict) else None
            r_detail = f"CPU {cpu}%" if cpu is not None else "Роутер отвечает"
    elif r_sub.get("ok") is True:
        r_age = max(0, int(now_ts - r_sub["last_ok_ts"])) if r_sub.get("last_ok_ts") else None
        r_state = "ok"
        r_label = "Онлайн"
        r_detail = "Роутер отвечает на фоновый опрос"
    elif r_sub.get("ok") is False:
        r_age = max(0, int(now_ts - r_sub["last_ok_ts"])) if r_sub.get("last_ok_ts") else None
        r_state = "offline"
        r_label = "Нет связи"
        r_detail = r_sub.get("error") or "Роутер не отвечает"
    else:
        r_age = None
        r_state = "unknown"
        r_label = "Нет данных"
        r_detail = "Опрос роутера ещё не выполнялся"
    components["router"] = {"state": r_state, "age_seconds": r_age, "label": r_label, "detail": r_detail, "tab": "overview"}

    # 2. WAN
    wan_sub = subs.get("wan") or {}
    wan_age = max(0, int(now_ts - wan_sub["last_ok_ts"])) if wan_sub.get("last_ok_ts") else None
    if getattr(monitor_mod, "_wan_is_down", False) or wan_sub.get("ok") is False:
        w_state, w_label, w_detail = "offline", "Нет интернета", wan_sub.get("error") or "Внешний канал WAN недоступен"
    elif wan_sub.get("ok") is True:
        w_state, w_label, w_detail = "ok", "Доступен", "Внешний канал работает"
    else:
        w_state, w_label, w_detail = "unknown", "Нет данных", "Проверка WAN ещё не выполнялась"
    components["wan"] = {"state": w_state, "age_seconds": wan_age, "label": w_label, "detail": w_detail, "tab": "quality"}

    # 3. Podkop VPN
    pk_sub = subs.get("podkop") or {}
    pk_state_raw = getattr(monitor_mod, "_last_podkop_state", None)
    pk_age = max(0, int(now_ts - pk_sub["last_ok_ts"])) if pk_sub.get("last_ok_ts") else None
    if pk_state_raw == "running" or pk_sub.get("ok") is True:
        pk_state, pk_label, pk_detail = "ok", "Работает", "sing-box запущен"
    elif pk_state_raw == "stopped":
        pk_state, pk_label, pk_detail = "degraded", "Остановлен", "Podkop (sing-box) не запущен"
    elif pk_sub.get("ok") is False:
        pk_state, pk_label, pk_detail = "degraded", "Ошибка", pk_sub.get("error") or "Не удалось проверить Podkop"
    else:
        pk_state, pk_label, pk_detail = "unknown", "Нет данных", "Статус Podkop ещё не получен"
    components["podkop"] = {"state": pk_state, "age_seconds": pk_age, "label": pk_label, "detail": pk_detail, "tab": "podkop"}

    # 4. DNS (inferred from WAN + router health without extra network I/O)
    if w_state == "ok" and r_state == "ok":
        dns_state, dns_label, dns_detail = "ok", "Работает", "Сбоев DNS не зафиксировано"
    elif w_state == "offline" or r_state == "offline":
        dns_state, dns_label, dns_detail = "unknown", "Зависит от сети", "Нет базовой связи"
    else:
        dns_state, dns_label, dns_detail = "unknown", "Нет данных", "Нет свежих наблюдений DNS"
    components["dns"] = {"state": dns_state, "age_seconds": wan_age, "label": dns_label, "detail": dns_detail, "tab": "adblock"}

    # 5. Wi-Fi & Devices (from cached snapshot only)
    online_count = 0
    unknown_count = 0
    if dev_snap is not None and isinstance(dev_snap.get("data"), list):
        devs = dev_snap["data"]
        online_count = sum(1 for d in devs if d.get("online"))
        unknown_count = sum(1 for d in devs if d.get("unknown"))
        d_age = int(round(dev_snap["sample_age_seconds"]))
        if dev_snap["stale"]:
            wf_state = "degraded"
            wf_label = f"{online_count} устр. (устарело)"
            wf_detail = "Снимок списка устройств устарел"
        elif unknown_count > 0:
            wf_state = "degraded"
            wf_label = f"{online_count} устр. (+{unknown_count} новых)"
            wf_detail = f"Обнаружено неизвестных устройств: {unknown_count}"
        else:
            wf_state = "ok"
            wf_label = f"{online_count} онлайн"
            wf_detail = "Все активные устройства известны"
    else:
        d_age = None
        wf_state, wf_label, wf_detail = "unknown", "Нет данных", "Снимок устройств ещё не загружен"
    components["wifi"] = {
        "state": wf_state,
        "age_seconds": d_age,
        "label": wf_label,
        "detail": wf_detail,
        "online_count": online_count,
        "unknown_count": unknown_count,
        "tab": "devices",
    }

    # 6. Backup (lightweight metadata check, zero SHA-256 I/O)
    bkp = _inspect_backups_lightweight(backup_dir)
    bkp["tab"] = "backups"
    components["backup"] = bkp

    # 7. Background Monitor
    m_age = health.get("age_sec")
    if health.get("monitor_ok"):
        m_state, m_label, m_detail = "ok", "Активен", f"Последний цикл {m_age or 0} с назад"
    elif health.get("state") in ("running", "starting") and m_age is None:
        m_state, m_label, m_detail = "unknown", "Запуск", "Ожидание первого цикла мониторинга"
    elif health.get("state") == "stopped":
        m_state, m_label, m_detail = "unknown", "Остановлен", "Фоновый монитор не запущен"
    else:
        m_state, m_label, m_detail = "degraded", "Проблема", health.get("last_monitor_error") or "Сбой фонового цикла"
    components["monitor"] = {"state": m_state, "age_seconds": m_age, "label": m_label, "detail": m_detail, "tab": "diag"}

    # 8. Notifications outbox
    ob = health.get("outbox") or {}
    failed_n = int(ob.get("failed", 0) or 0)
    pending_n = int(ob.get("pending", 0) or 0)
    if failed_n > 0:
        n_state, n_label, n_detail = "degraded", f"Ошибок: {failed_n}", "Есть недоставленные уведомления Telegram"
    elif pending_n > 0:
        n_state, n_label, n_detail = "ok", f"В очереди: {pending_n}", "Ожидают отправки"
    else:
        n_state, n_label, n_detail = "ok", "Порядок", "Очередь пуста"
    components["notifications"] = {"state": n_state, "age_seconds": 0, "label": n_label, "detail": n_detail, "tab": "telegram"}

    # 9. TVs (an OFF TV is NEVER an issue!)
    tv_online_names: list[str] = []
    tv_age = None
    if svc_snap is not None and isinstance(svc_snap.get("data"), list):
        tv_age = int(round(svc_snap["sample_age_seconds"]))
        for s in svc_snap["data"]:
            if s.get("id") in ("lgtv", "samsungtv") and s.get("online"):
                tv_online_names.append(s.get("name") or s.get("id"))
    if tv_online_names:
        tv_label = ", ".join(tv_online_names)
        tv_detail = "Включены"
    else:
        tv_label = "Выключены"
        tv_detail = "Телевизоры в режиме ожидания (норма)"
    components["tv"] = {"state": "ok", "age_seconds": tv_age, "label": tv_label, "detail": tv_detail, "tab": "tv"}

    # Collect issues without flooding child issues when router is offline
    if r_state == "offline":
        issues.append({"component": "router", "severity": "offline", "title": "Нет связи с роутером AX3000T", "detail": r_detail, "tab": "overview"})
    else:
        if r_state == "degraded":
            issues.append({"component": "router", "severity": "degraded", "title": "Данные роутера устарели", "detail": r_detail, "tab": "overview"})
        if w_state == "offline":
            issues.append({"component": "wan", "severity": "offline", "title": "Нет выхода в интернет (WAN)", "detail": w_detail, "tab": "quality"})
        if pk_state == "degraded":
            issues.append({"component": "podkop", "severity": "degraded", "title": "Podkop VPN требует внимания", "detail": pk_detail, "tab": "podkop"})
        if wf_state == "degraded":
            issues.append({"component": "wifi", "severity": "degraded", "title": wf_label, "detail": wf_detail, "tab": "devices"})

    if bkp.get("state") == "degraded":
        issues.append({"component": "backup", "severity": "degraded", "title": f"Бэкапы: {bkp.get('label')}", "detail": bkp.get("detail", ""), "tab": "backups"})
    if n_state == "degraded":
        issues.append({"component": "notifications", "severity": "degraded", "title": "Ошибки доставки Telegram", "detail": n_detail, "tab": "telegram"})

    # 24h quality summary from SQLite (zero network I/O)
    quality_24h = None
    try:
        if os.path.exists(monitor_mod.HISTORY_DB):
            quality_24h = monitor_mod.get_network_quality_report().get("last_24h")
    except Exception:
        quality_24h = None

    # Overall state calculation: never false green when core observations are missing
    core_states = (r_state, w_state)
    if r_state == "offline" or w_state == "offline":
        overall_state = "offline"
        summary_text = issues[0]["title"] if issues else "Проблема со связью"
    elif any(c["state"] == "degraded" for k, c in components.items() if k != "tv"):
        overall_state = "degraded"
        summary_text = issues[0]["title"] if issues else "Есть предупреждения"
    elif all(s == "unknown" for s in core_states):
        overall_state = "unknown"
        summary_text = "Недостаточно данных наблюдений"
    else:
        overall_state = "ok"
        summary_text = "Дома всё работает"

    # Freshness age = min known age of core snapshots
    known_ages = [a for a in (r_age, wan_age, d_age) if isinstance(a, (int, float))]
    min_age = min(known_ages) if known_ages else None

    return {
        "ok": True,
        "state": overall_state,
        "summary": summary_text,
        "updated_at": updated_at,
        "age_seconds": min_age,
        "components": components,
        "issues": issues,
        "quality_24h": quality_24h,
    }
