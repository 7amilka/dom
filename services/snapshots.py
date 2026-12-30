"""Shared in-memory snapshot cache with single-flight coalescing and stale fallback."""

from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable

DEFAULT_TTLS: dict[str, float] = {
    "router_stats": 5.0,
    "devices": 30.0,
    "services": 30.0,
}


class SnapshotManager:
    """Thread-safe snapshot cache with per-key TTL, single-flight coalescing, and stale fallback."""

    def __init__(self, ttls: dict[str, float] | None = None, time_fn: Callable[[], float] | None = None):
        self._ttls = dict(DEFAULT_TTLS)
        if ttls:
            self._ttls.update(ttls)
        self._monotonic = time_fn or time.monotonic
        self._lock = threading.Lock()
        # key -> {"data": Any, "fetched_mono": float, "fetched_at": float, "last_error": str}
        self._entries: dict[str, dict[str, Any]] = {}
        # key -> {"event": threading.Event, "data": Any, "error": Exception | None}
        self._inflight: dict[str, dict[str, Any]] = {}

    def get_ttl(self, key: str) -> float:
        return float(self._ttls.get(key, 10.0))

    def get(
        self,
        key: str,
        fetcher: Callable[[], Any],
        ttl: float | None = None,
        force_refresh: bool = False,
    ) -> tuple[Any, dict[str, Any]]:
        effective_ttl = float(ttl if ttl is not None else self.get_ttl(key))
        now_mono = self._monotonic()

        with self._lock:
            entry = self._entries.get(key)
            if not force_refresh and entry is not None:
                age = max(0.0, now_mono - entry["fetched_mono"])
                if age < effective_ttl:
                    return copy.deepcopy(entry["data"]), {
                        "stale": False,
                        "snapshot_age_seconds": round(age, 2),
                        "fetched_at": entry["fetched_at"],
                    }

            inflight = self._inflight.get(key)
            if inflight is None:
                inflight = {"event": threading.Event(), "data": None, "meta": None, "error": None}
                self._inflight[key] = inflight
                is_leader = True
            else:
                is_leader = False

        if not is_leader:
            inflight["event"].wait()
            if inflight["error"] is not None:
                raise inflight["error"]
            return copy.deepcopy(inflight["data"]), dict(inflight["meta"])

        # Leader executes the single-flight fetch
        try:
            fresh = fetcher()
            fetched_mono = self._monotonic()
            fetched_at = time.time()
            meta = {
                "stale": False,
                "snapshot_age_seconds": 0.0,
                "fetched_at": fetched_at,
            }
            with self._lock:
                self._entries[key] = {
                    "data": copy.deepcopy(fresh),
                    "fetched_mono": fetched_mono,
                    "fetched_at": fetched_at,
                    "last_error": "",
                }
                inflight["data"] = copy.deepcopy(fresh)
                inflight["meta"] = dict(meta)
                self._inflight.pop(key, None)
                inflight["event"].set()
            return copy.deepcopy(fresh), meta
        except Exception as exc:
            with self._lock:
                cached = self._entries.get(key)
                if cached is not None:
                    age = max(0.0, self._monotonic() - cached["fetched_mono"])
                    cached["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                    meta = {
                        "stale": True,
                        "snapshot_age_seconds": round(age, 2),
                        "fetched_at": cached["fetched_at"],
                        "error": cached["last_error"],
                    }
                    inflight["data"] = copy.deepcopy(cached["data"])
                    inflight["meta"] = dict(meta)
                    self._inflight.pop(key, None)
                    inflight["event"].set()
                    return copy.deepcopy(cached["data"]), meta

                inflight["error"] = exc
                self._inflight.pop(key, None)
                inflight["event"].set()
            raise

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict[str, dict[str, Any]]:
        now_mono = self._monotonic()
        with self._lock:
            out = {}
            for k, v in self._entries.items():
                age = max(0.0, now_mono - v["fetched_mono"])
                out[k] = {
                    "age_seconds": round(age, 2),
                    "fetched_at": v["fetched_at"],
                    "stale": age >= self.get_ttl(k),
                    "last_error": v["last_error"],
                }
            return out
