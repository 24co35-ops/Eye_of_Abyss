"""Request-ID correlation context and lightweight per-service telemetry."""

from __future__ import annotations

import contextvars
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("eob_request_id", default="")

_MAX_LATENCY_SAMPLES = 512


class ServiceMetrics:
    """In-memory bounded metrics registry exposed by each FastAPI service at /metrics."""

    def __init__(self, service_name: str) -> None:
        self.service_name = service_name
        self._lock = threading.Lock()
        self._inflight = 0
        self._requests_total = 0
        self._errors_5xx = 0
        self._rate_limited_429 = 0
        self._provider_calls = 0
        self._provider_errors = 0
        self._latencies_ms: deque[float] = deque(maxlen=_MAX_LATENCY_SAMPLES)
        self._stores: dict[str, Callable[[], dict[str, Any]]] = {}
        self._extra: dict[str, Callable[[], Any]] = {}

    def inc_inflight(self, delta: int) -> None:
        with self._lock:
            self._inflight = max(0, self._inflight + delta)

    def record_request(self, status_code: int, duration_ms: float) -> None:
        with self._lock:
            self._requests_total += 1
            if status_code >= 500:
                self._errors_5xx += 1
            elif status_code == 429:
                self._rate_limited_429 += 1
            self._latencies_ms.append(float(duration_ms))

    def record_provider(self, *, ok: bool) -> None:
        with self._lock:
            self._provider_calls += 1
            if not ok:
                self._provider_errors += 1

    def register_store(self, name: str, store: Any) -> None:
        self._stores[name] = store.stats

    def register_gauge(self, name: str, fn: Callable[[], Any]) -> None:
        self._extra[name] = fn

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._latencies_ms)
            n = len(samples)
            p50 = samples[int(0.5 * n)] if n else 0.0
            p95 = samples[min(n - 1, int(0.95 * n))] if n else 0.0
            avg = round(sum(samples) / n, 2) if n else 0.0
            provider_err_rate = (
                round(self._provider_errors / self._provider_calls, 4)
                if self._provider_calls
                else 0.0
            )
            data: dict[str, Any] = {
                "service": self.service_name,
                "inflight_requests": self._inflight,
                "requests_total": self._requests_total,
                "errors_5xx": self._errors_5xx,
                "rate_limited_429": self._rate_limited_429,
                "latency_ms": {"avg": avg, "p50": round(p50, 2), "p95": round(p95, 2), "samples": n},
                "provider_calls": self._provider_calls,
                "provider_errors": self._provider_errors,
                "provider_error_rate": provider_err_rate,
                "stores": {k: fn() for k, fn in self._stores.items()},
            }
        for k, fn in self._extra.items():
            try:
                data[k] = fn()
            except Exception:
                data[k] = None
        return data

