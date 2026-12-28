"""Bounded in-memory TTL + size-limited store for jobs, caches, and vector fallback."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from typing import Any


def estimate_entry_bytes(value: Any) -> int:
    """Fast approximate footprint in bytes without crashing on arbitrary objects."""
    try:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return len(value)
        if isinstance(value, str):
            return len(value.encode("utf-8", errors="ignore"))
        return len(json.dumps(value, default=str, separators=(",", ":")))
    except Exception:
        return sys.getsizeof(value)


class BoundedTTLStore:
    """Thread-safe OrderedDict store enforcing TTL, max entry count, and max byte budget."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 3600.0,
        max_entries: int = 500,
        max_bytes: int | None = 128 * 1024 * 1024,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be positive or None")

        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes) if max_bytes is not None else None
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._items: OrderedDict[str, tuple[float, int, Any]] = OrderedDict()
        self._total_bytes = 0
        self.evictions_ttl = 0
        self.evictions_capacity = 0

    def _evict_expired_locked(self, now: float) -> None:
        expired_keys = [
            k for k, (expires_at, _, _) in self._items.items() if expires_at <= now
        ]
        for k in expired_keys:
            _, size, _ = self._items.pop(k)
            self._total_bytes -= size
            self.evictions_ttl += 1

    def _enforce_limits_locked(self) -> None:
        while len(self._items) > self.max_entries or (
            self.max_bytes is not None
            and len(self._items) > 1
            and self._total_bytes > self.max_bytes
        ):
            _, (_, size, _) = self._items.popitem(last=False)
            self._total_bytes -= size
            self.evictions_capacity += 1

    def set(self, key: str, value: Any, ttl_seconds: float | None = None) -> None:
        now = self._clock()
        ttl = float(ttl_seconds) if ttl_seconds is not None else self.ttl_seconds
        size = estimate_entry_bytes(value)
        with self._lock:
            self._evict_expired_locked(now)
            if key in self._items:
                _, old_size, _ = self._items.pop(key)
                self._total_bytes -= old_size
            self._items[key] = (now + ttl, size, value)
            self._total_bytes += size
            self._enforce_limits_locked()

    def get(self, key: str, default: Any = None) -> Any:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            entry = self._items.get(key)
            if entry is None:
                return default
            self._items.move_to_end(key)
            return entry[2]

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __getitem__(self, key: str) -> Any:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            entry = self._items.get(key)
            if entry is None:
                raise KeyError(key)
            self._items.move_to_end(key)
            return entry[2]

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return key in self._items

    def __len__(self) -> int:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return len(self._items)

    def __delitem__(self, key: str) -> None:
        with self._lock:
            _, size, _ = self._items.pop(key)
            self._total_bytes -= size

    def pop(self, key: str, default: Any = None) -> Any:
        with self._lock:
            entry = self._items.pop(key, None)
            if entry is None:
                return default
            self._total_bytes -= entry[1]
            return entry[2]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0

    def values(self) -> list[Any]:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return [v for (_, _, v) in self._items.values()]

    def keys(self) -> list[str]:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return list(self._items.keys())

    def items(self) -> list[tuple[str, Any]]:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return [(k, v) for k, (_, _, v) in self._items.items()]

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            before = len(self._items)
            self._evict_expired_locked(now)
            return before - len(self._items)

    def stats(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return {
                "entries": len(self._items),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "total_bytes": self._total_bytes,
                "max_bytes": self.max_bytes,
                "evictions_ttl": self.evictions_ttl,
                "evictions_capacity": self.evictions_capacity,
            }


JobStore = BoundedTTLStore

