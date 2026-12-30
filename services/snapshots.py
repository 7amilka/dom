"""Shared in-memory snapshot cache with generation-safe invalidation, single-flight coalescing, and stale fallback."""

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

DEFAULT_WAIT_TIMEOUT_SEC = 15.0


class SnapshotManager:
    """Thread-safe snapshot cache with per-key TTL, generation tracking, single-flight coalescing, and stale fallback."""

    def __init__(
        self,
        ttls: dict[str, float] | None = None,
        time_fn: Callable[[], float] | None = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_SEC,
    ):
        self._ttls = dict(DEFAULT_TTLS)
        if ttls:
            self._ttls.update(ttls)
        self._monotonic = time_fn or time.monotonic
        self._wait_timeout = float(wait_timeout)
        self._lock = threading.Lock()
        # key -> {"data": Any, "fetched_mono": float, "fetched_at": float, "sampled_at": float, "last_error": str}
        self._entries: dict[str, dict[str, Any]] = {}
        # key -> {"event": threading.Event, "data": Any, "meta": dict | None, "error": Exception | None, "gen": int}
        self._inflight: dict[str, dict[str, Any]] = {}
        # key -> monotonic generation counter incremented on invalidate/clear
        self._generations: dict[str, int] = {}

    def get_ttl(self, key: str) -> float:
        return float(self._ttls.get(key, 10.0))

    @staticmethod
    def _extract_sampled_at(fresh: Any, fetched_at: float, sampled_at_fn: Callable[[Any], float | None] | None) -> float:
        val = None
        if sampled_at_fn is not None:
            try:
                val = sampled_at_fn(fresh)
            except Exception:
                val = None
        elif isinstance(fresh, dict) and isinstance(fresh.get("ts"), (int, float)):
            cand = float(fresh["ts"])
            if cand > 1_000_000_000:
                val = cand
        if isinstance(val, (int, float)) and val > 0:
            return min(fetched_at, float(val))
        return fetched_at

    def get(
        self,
        key: str,
        fetcher: Callable[[], Any],
        ttl: float | None = None,
        force_refresh: bool = False,
        wait_timeout: float | None = None,
        sampled_at_fn: Callable[[Any], float | None] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        effective_ttl = float(ttl if ttl is not None else self.get_ttl(key))
        effective_wait = float(wait_timeout if wait_timeout is not None else self._wait_timeout)
        now_mono = self._monotonic()

        with self._lock:
            entry = self._entries.get(key)
            if not force_refresh and entry is not None:
                cache_age = max(0.0, now_mono - entry["fetched_mono"])
                if cache_age < effective_ttl:
                    sample_age = max(cache_age, max(0.0, time.time() - entry["sampled_at"]))
                    return copy.deepcopy(entry["data"]), {
                        "stale": False,
                        "snapshot_age_seconds": round(sample_age, 2),
                        "sample_age_seconds": round(sample_age, 2),
                        "cache_age_seconds": round(cache_age, 2),
                        "fetched_at": entry["fetched_at"],
                        "sampled_at": entry["sampled_at"],
                    }

            cur_gen = self._generations.get(key, 0)
            inflight = self._inflight.get(key)
            if inflight is None or inflight.get("gen") != cur_gen:
                inflight = {
                    "event": threading.Event(),
                    "data": None,
                    "meta": None,
                    "error": None,
                    "gen": cur_gen,
                }
                self._inflight[key] = inflight
                is_leader = True
                start_gen = cur_gen
            else:
                is_leader = False
                start_gen = inflight["gen"]

        if not is_leader:
            signaled = inflight["event"].wait(timeout=effective_wait)
            if not signaled:
                raise TimeoutError(f"Snapshot wait timeout for '{key}' after {effective_wait:.1f}s")
            if inflight["error"] is not None:
                raise inflight["error"]
            return copy.deepcopy(inflight["data"]), dict(inflight["meta"])

        # Leader executes the single-flight fetch
        try:
            fresh = fetcher()
            fetched_mono = self._monotonic()
            fetched_at = time.time()
            sampled_at = self._extract_sampled_at(fresh, fetched_at, sampled_at_fn)
            sample_age = max(0.0, fetched_at - sampled_at)
            with self._lock:
                still_valid = (self._generations.get(key, 0) == start_gen)
                meta = {
                    "stale": not still_valid,
                    "snapshot_age_seconds": round(sample_age, 2),
                    "sample_age_seconds": round(sample_age, 2),
                    "cache_age_seconds": 0.0,
                    "fetched_at": fetched_at,
                    "sampled_at": sampled_at,
                }
                if still_valid:
                    self._entries[key] = {
                        "data": copy.deepcopy(fresh),
                        "fetched_mono": fetched_mono,
                        "fetched_at": fetched_at,
                        "sampled_at": sampled_at,
                        "last_error": "",
                    }
                inflight["data"] = copy.deepcopy(fresh)
                inflight["meta"] = dict(meta)
                if self._inflight.get(key) is inflight:
                    self._inflight.pop(key, None)
                inflight["event"].set()
            return copy.deepcopy(fresh), meta
        except Exception as exc:
            with self._lock:
                cached = self._entries.get(key)
                if cached is not None and self._generations.get(key, 0) == start_gen:
                    cache_age = max(0.0, self._monotonic() - cached["fetched_mono"])
                    sample_age = max(cache_age, max(0.0, time.time() - cached["sampled_at"]))
                    cached["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                    meta = {
                        "stale": True,
                        "snapshot_age_seconds": round(sample_age, 2),
                        "sample_age_seconds": round(sample_age, 2),
                        "cache_age_seconds": round(cache_age, 2),
                        "fetched_at": cached["fetched_at"],
                        "sampled_at": cached["sampled_at"],
                        "error": cached["last_error"],
                    }
                    inflight["data"] = copy.deepcopy(cached["data"])
                    inflight["meta"] = dict(meta)
                    if self._inflight.get(key) is inflight:
                        self._inflight.pop(key, None)
                    inflight["event"].set()
                    return copy.deepcopy(cached["data"]), meta

                inflight["error"] = exc
                if self._inflight.get(key) is inflight:
                    self._inflight.pop(key, None)
                inflight["event"].set()
            raise

    def peek(self, key: str) -> dict[str, Any] | None:
        """Read-only inspection of cached snapshot without triggering any fetch or I/O."""
        now_mono = self._monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            cache_age = max(0.0, now_mono - entry["fetched_mono"])
            sample_age = max(cache_age, max(0.0, time.time() - entry["sampled_at"]))
            return {
                "data": copy.deepcopy(entry["data"]),
                "stale": cache_age >= self.get_ttl(key),
                "cache_age_seconds": round(cache_age, 2),
                "sample_age_seconds": round(sample_age, 2),
                "fetched_at": entry["fetched_at"],
                "sampled_at": entry["sampled_at"],
                "last_error": entry["last_error"],
            }

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)
            self._generations[key] = self._generations.get(key, 0) + 1

    def clear(self) -> None:
        with self._lock:
            all_keys = set(self._entries) | set(self._inflight) | set(self._generations)
            for k in all_keys:
                self._generations[k] = self._generations.get(k, 0) + 1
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
                    "sampled_at": v["sampled_at"],
                    "stale": age >= self.get_ttl(k),
                    "last_error": v["last_error"],
                    "generation": self._generations.get(k, 0),
                }
            return out
