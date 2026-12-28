"""Hardened security, rate limiting, body size enforcement, and request logging middleware."""

from __future__ import annotations

import ipaddress
import json
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from shared.logging_config import setup_logger
from shared.observability import ServiceMetrics, request_id_ctx

logger = setup_logger("eob.security")

# Hard limit for file uploads and JSON payloads: 100 MB
MAX_BODY_SIZE_BYTES = int(os.getenv("MAX_BODY_SIZE_MB", "100")) * 1024 * 1024
_MAX_RATE_CLIENTS = 10_000


def _parse_trusted_cidrs() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("TRUSTED_PROXY_CIDRS", "").strip()
    if not raw:
        return []
    nets = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_CIDRS entry: %s", item)
    return nets


def _is_trusted_proxy(host: str | None) -> bool:
    if not host:
        return False
    nets = _parse_trusted_cidrs()
    if not nets:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in nets)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Injects OWASP security headers on every HTTP response."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob: https:; "
            "font-src 'self' data:; "
            "connect-src 'self' ws: wss: http: https:; "
            "frame-ancestors 'none'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self';"
        )
        if os.getenv("ENVIRONMENT", "").lower() in ("production", "prod") or request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
        return response


class _BodyTooLargeError(Exception):
    """Internal sentinel raised when streamed ASGI request body exceeds max_bytes."""


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing hard request body size limit (including chunked streams)."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_SIZE_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length.decode("ascii")) > self.max_bytes:
                    await self._send_413(send)
                    return
            except ValueError:
                pass

        bytes_received = 0
        response_started = False

        async def _bounded_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message["type"] == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > self.max_bytes:
                    raise _BodyTooLargeError()
            return message

        async def _tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _bounded_receive, _tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                await self._send_413(send)

    async def _send_413(self, send: Send) -> None:
        limit_mb = max(1, self.max_bytes // (1024 * 1024))
        body = json.dumps({
            "error": "payload_too_large",
            "detail": f"Request body exceeds maximum size limit of {limit_mb} MB ({self.max_bytes} bytes).",
        }).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window rate limiter keyed by verified user.sub or trusted client IP."""

    def __init__(self, app, requests_per_minute: int | None = None):
        super().__init__(app)
        self.rpm = requests_per_minute or int(os.getenv("RATE_LIMIT_PER_MINUTE", "120"))
        self.max_clients = _MAX_RATE_CLIENTS
        self.history: OrderedDict[str, list[float]] = OrderedDict()
        self.exempt_paths = {"/health", "/ready", "/docs", "/openapi.json", "/redoc", "/favicon.ico", "/metrics"}
        self._redis = None
        self._init_redis()

    def _init_redis(self):
        redis_url = os.getenv("REDIS_URL")
        if redis_url:
            try:
                import redis
                self._redis = redis.from_url(redis_url, socket_timeout=1.0, socket_connect_timeout=1.0)
            except Exception:
                self._redis = None

    def _resolve_client_id(self, request: Request) -> str:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_tok = auth_header[7:].strip()
            if raw_tok:
                try:
                    from shared.auth import decode_access_token
                    payload = decode_access_token(raw_tok)
                    if payload.sub:
                        return f"user:{payload.sub}"
                except Exception:
                    # Invalid bearer token falls through to IP-based limiting
                    pass

        peer_host = request.client.host if request.client else "unknown"
        if _is_trusted_proxy(peer_host):
            forwarded = request.headers.get("x-forwarded-for", "")
            first_hop = forwarded.split(",")[0].strip()
            if first_hop:
                return f"ip:{first_hop}"
        return f"ip:{peer_host}"

    def _check_redis(self, client_id: str, now: float) -> tuple[bool, int, int]:
        if not self._redis:
            return False, 0, 0
        try:
            key = f"eob:ratelimit:{client_id}"
            window_start = now - 60.0
            pipe = self._redis.pipeline()
            pipe.zremrangebyscore(key, 0, window_start)
            pipe.zcard(key)
            pipe.zadd(key, {f"{now}": now})
            pipe.expire(key, 65)
            _, count, _, _ = pipe.execute()

            if count > self.rpm:
                return False, 0, 60
            remaining = max(0, self.rpm - count)
            return True, remaining, 0
        except Exception:
            self._redis = None
            return False, 0, 0

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if path in self.exempt_paths:
            return await call_next(request)

        client_id = self._resolve_client_id(request)
        now = time.time()
        window_start = now - 60.0

        if self._redis is not None:
            allowed, remaining, retry_after = self._check_redis(client_id, now)
            if self._redis is not None:
                if not allowed:
                    return JSONResponse(
                        status_code=429,
                        content={
                            "error": "rate_limit_exceeded",
                            "detail": f"Rate limit of {self.rpm} requests/minute exceeded. Try again in {retry_after}s.",
                        },
                        headers={"Retry-After": str(max(1, retry_after))},
                    )
                response = await call_next(request)
                response.headers["X-RateLimit-Limit"] = str(self.rpm)
                response.headers["X-RateLimit-Remaining"] = str(remaining)
                return response

        # Bounded in-memory sliding window fallback
        recent = [t for t in self.history.get(client_id, []) if t > window_start]
        if len(recent) >= self.rpm:
            self.history[client_id] = recent
            self.history.move_to_end(client_id)
            retry_after = int(60.0 - (now - recent[0])) + 1
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limit_exceeded",
                    "detail": f"Rate limit of {self.rpm} requests/minute exceeded. Try again in {retry_after}s.",
                },
                headers={"Retry-After": str(max(1, retry_after))},
            )

        recent.append(now)
        self.history[client_id] = recent
        self.history.move_to_end(client_id)
        while len(self.history) > self.max_clients:
            self.history.popitem(last=False)

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(self.rpm)
        response.headers["X-RateLimit-Remaining"] = str(max(0, self.rpm - len(recent)))
        return response


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Propagates X-Request-ID, records bounded latency/status metrics, and logs requests."""

    def __init__(self, app: ASGIApp, metrics: ServiceMetrics | None = None):
        super().__init__(app)
        self.metrics = metrics

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        start_time = time.time()
        path = request.url.path
        method = request.method
        req_id = request.headers.get("X-Request-ID", "").strip() or uuid.uuid4().hex[:16]
        token = request_id_ctx.set(req_id)
        if self.metrics is not None:
            self.metrics.inc_inflight(1)

        try:
            response = await call_next(request)
            duration_ms = round((time.time() - start_time) * 1000, 2)
            response.headers["X-Request-ID"] = req_id
            if self.metrics is not None:
                self.metrics.record_request(response.status_code, duration_ms)
            if path not in {"/health", "/ready", "/metrics"}:
                logger.info(
                    f"{method} {path} -> {response.status_code} ({duration_ms}ms)",
                    extra={
                        "request_id": req_id,
                        "http_method": method,
                        "path": path,
                        "status_code": response.status_code,
                        "duration_ms": duration_ms,
                    },
                )
            return response
        except Exception as exc:
            duration_ms = round((time.time() - start_time) * 1000, 2)
            if self.metrics is not None:
                self.metrics.record_request(500, duration_ms)
            logger.error(
                f"Unhandled error in {method} {path}: {exc} ({duration_ms}ms)",
                exc_info=True,
                extra={
                    "request_id": req_id,
                    "http_method": method,
                    "path": path,
                    "duration_ms": duration_ms,
                },
            )
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_server_error",
                    "detail": "An internal server error occurred.",
                    "request_id": req_id,
                },
                headers={"X-Request-ID": req_id},
            )
        finally:
            if self.metrics is not None:
                self.metrics.inc_inflight(-1)
            request_id_ctx.reset(token)
