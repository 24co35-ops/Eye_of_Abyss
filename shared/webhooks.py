"""Webhook event notification system for Eye of Abyss."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import UTC, datetime
from typing import Any
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet
from pydantic import BaseModel, Field

from shared.bounded_store import BoundedTTLStore
from shared.logging_config import setup_logger
from shared.net_guard import UnsafeUrlError, assert_public_http_url
from shared.runtime_config import is_production

logger = setup_logger("eob.webhooks")

WEBHOOK_RETRY_ATTEMPTS = int(os.getenv("WEBHOOK_RETRY_ATTEMPTS", "3"))
WEBHOOK_RETRY_BASE_SEC = float(os.getenv("WEBHOOK_RETRY_BASE_SEC", "0.5"))
_DLQ = BoundedTTLStore(ttl_seconds=86400, max_entries=500, max_bytes=16 * 1024 * 1024)


def _fernet() -> Fernet:
    """Derive symmetric Fernet key from JWT_SECRET for at-rest webhook secret encryption."""
    secret = os.getenv("WEBHOOK_ENCRYPTION_KEY") or os.getenv("JWT_SECRET") or "eob-dev-secret-minimum-32-chars-long-jwt_secret"
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def _encrypt_secret(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def _decrypt_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except Exception:
        return ciphertext


class WebhookSubscription(BaseModel):
    id: str = Field(default_factory=lambda: hashlib.sha256(os.urandom(16)).hexdigest()[:12])
    url: str
    encrypted_secret: str
    events: list[str] = Field(default_factory=lambda: ["*"])
    is_active: bool = True
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class WebhookPublicView(BaseModel):
    id: str
    url: str
    events: list[str]
    is_active: bool
    created_at: str
    secret_redacted: bool = True


_WEBHOOKS: dict[str, WebhookSubscription] = {}
_REDIS_CLIENT = None


def _get_redis():
    global _REDIS_CLIENT
    if _REDIS_CLIENT is None:
        url = os.getenv("REDIS_URL")
        if url:
            try:
                import redis
                _REDIS_CLIENT = redis.from_url(url, socket_timeout=1.5, socket_connect_timeout=1.5, decode_responses=True)
            except Exception:
                _REDIS_CLIENT = None
    return _REDIS_CLIENT


def register_webhook(url: str, secret: str | None = None, events: list[str] | None = None) -> dict[str, Any]:
    """Register a webhook, store secret encrypted, and return plaintext secret once."""
    try:
        url = assert_public_http_url(url, https_only=is_production())
    except UnsafeUrlError as exc:
        raise ValueError(str(exc)) from exc

    plaintext_secret = secret or hashlib.sha256(os.urandom(32)).hexdigest()
    sub = WebhookSubscription(
        url=url,
        encrypted_secret=_encrypt_secret(plaintext_secret),
        events=events or ["*"],
    )
    r = _get_redis()
    if r:
        try:
            r.hset("eob:webhooks", sub.id, sub.model_dump_json())
        except Exception:
            _WEBHOOKS[sub.id] = sub
    else:
        _WEBHOOKS[sub.id] = sub
    logger.info(f"Registered webhook {sub.id} -> {url} for events: {sub.events}")
    return {
        "id": sub.id,
        "url": sub.url,
        "secret": plaintext_secret,
        "events": sub.events,
        "is_active": sub.is_active,
        "created_at": sub.created_at,
    }


def _list_raw_webhooks() -> list[WebhookSubscription]:
    r = _get_redis()
    if r:
        try:
            items = r.hgetall("eob:webhooks")
            if items:
                return [WebhookSubscription.model_validate_json(v) for v in items.values()]
        except Exception:
            pass
    return list(_WEBHOOKS.values())


def list_webhooks() -> list[WebhookPublicView]:
    """List active webhook subscriptions with secrets redacted (write-only)."""
    return [
        WebhookPublicView(
            id=sub.id,
            url=sub.url,
            events=sub.events,
            is_active=sub.is_active,
            created_at=sub.created_at,
        )
        for sub in _list_raw_webhooks()
    ]


def remove_webhook(sub_id: str) -> bool:
    """Remove a webhook subscription."""
    r = _get_redis()
    deleted = False
    if r:
        try:
            deleted = bool(r.hdel("eob:webhooks", sub_id))
        except Exception:
            pass
    if sub_id in _WEBHOOKS:
        del _WEBHOOKS[sub_id]
        deleted = True
    if deleted:
        logger.info(f"Removed webhook {sub_id}")
    return deleted


def _record_dlq(sub: WebhookSubscription, event_type: str, payload_bytes: bytes, error: str) -> None:
    entry = {
        "id": hashlib.sha256(f"{sub.id}:{event_type}:{time.time()}".encode()).hexdigest()[:16],
        "subscription_id": sub.id,
        "url": sub.url,
        "event": event_type,
        "error": error,
        "failed_at": datetime.now(UTC).isoformat(),
        "payload_size": len(payload_bytes),
    }
    _DLQ.set(entry["id"], entry)
    r = _get_redis()
    if r:
        try:
            r.lpush("eob:webhooks:dlq", json.dumps(entry))
            r.ltrim("eob:webhooks:dlq", 0, 499)
        except Exception:
            pass


def list_webhook_dlq() -> list[dict[str, Any]]:
    """Return recent permanently failed webhook deliveries from the DLQ."""
    r = _get_redis()
    if r:
        try:
            raw_items = r.lrange("eob:webhooks:dlq", 0, 99)
            if raw_items:
                return [json.loads(item) for item in raw_items]
        except Exception:
            pass
    return list(_DLQ.values())


def _send_webhook_sync(url: str, secret: str, payload_bytes: bytes, event_type: str) -> tuple[bool, str]:
    """Send HTTP POST with HMAC-SHA256 signature. Returns (ok, error_detail)."""
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode() + payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    req = Request(
        url,
        data=payload_bytes,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "EyeOfAbyss-Webhook/1.0",
            "X-EOB-Event": event_type,
            "X-EOB-Timestamp": timestamp,
            "X-EOB-Signature": f"sha256={signature}",
        },
        method="POST",
    )

    try:
        assert_public_http_url(url, https_only=is_production())
        with urlopen(req, timeout=5.0) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"HTTP {resp.status}"
    except Exception as exc:
        logger.warning(f"Webhook delivery failed for {url} ({event_type}): {exc}")
        return False, str(exc)


async def _deliver_with_retries(
    sub: WebhookSubscription,
    event_type: str,
    payload_bytes: bytes,
    attempts: int | None = None,
    base_delay: float | None = None,
) -> bool:
    """Deliver webhook with exponential backoff; move to DLQ if all attempts fail."""
    max_attempts = max(1, attempts if attempts is not None else WEBHOOK_RETRY_ATTEMPTS)
    delay = base_delay if base_delay is not None else WEBHOOK_RETRY_BASE_SEC
    secret = _decrypt_secret(sub.encrypted_secret)
    last_err = "unknown error"

    for attempt in range(max_attempts):
        ok, err = await asyncio.to_thread(_send_webhook_sync, sub.url, secret, payload_bytes, event_type)
        if ok:
            return True
        last_err = err or "delivery failed"
        if attempt + 1 < max_attempts and delay > 0:
            jitter = (hashlib.sha256(f"{sub.id}:{attempt}".encode()).digest()[0] / 255.0) * (delay * 0.25)
            await asyncio.sleep(delay * (2**attempt) + jitter)

    _record_dlq(sub, event_type, payload_bytes, last_err)
    return False


async def dispatch_webhook_event(
    event_type: str,
    data: dict[str, Any],
    *,
    attempts: int | None = None,
    base_delay: float | None = None,
) -> int:
    """Dispatch an event to all matching webhook subscriptions with retries & DLQ."""
    payload = {
        "event": event_type,
        "timestamp": datetime.now(UTC).isoformat(),
        "data": data,
    }
    payload_bytes = json.dumps(payload, default=str).encode("utf-8")

    matching = [
        sub for sub in _list_raw_webhooks()
        if sub.is_active and ("*" in sub.events or event_type in sub.events)
    ]

    if not matching:
        return 0

    results = await asyncio.gather(
        *(_deliver_with_retries(sub, event_type, payload_bytes, attempts=attempts, base_delay=base_delay) for sub in matching),
        return_exceptions=True,
    )
    delivered = sum(1 for r in results if r is True)
    logger.info(f"Dispatched {event_type} to {len(matching)} endpoints ({delivered} succeeded)")
    return delivered
