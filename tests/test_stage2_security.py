"""Stage 2 security tests: chunked body 413, webhook secret redaction, refresh reuse, owner guards, CIDR rate limit."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


def _load_case_engine_app():
    from services.case_engine.main import app
    return app


@pytest.mark.asyncio
async def test_chunked_over_limit_body_returns_413():
    """RequestBodyLimitMiddleware enforces limit on chunked bodies (no Content-Length)."""
    from shared.middleware import RequestBodyLimitMiddleware

    app = FastAPI()
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=128)

    @app.post("/upload")
    async def upload(req: Request):
        body = await req.body()
        return {"len": len(body)}

    async def _chunked_gen():
        yield b"x" * 80
        yield b"y" * 80

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/upload", content=_chunked_gen())
        assert resp.status_code == 413
        assert resp.json()["error"] == "payload_too_large"


def test_webhook_secret_returned_once_and_redacted_on_get():
    """GET /webhooks must redact secrets (write-only), POST returns secret once."""
    from shared.auth import Role, create_access_token
    from shared.webhooks import _WEBHOOKS

    _WEBHOOKS.clear()
    app = _load_case_engine_app()
    sup_tok = create_access_token(str(uuid4()), Role.SUPERVISOR.value, "sup@test.local")
    headers = {"Authorization": f"Bearer {sup_tok}"}

    with TestClient(app) as client:
        res_post = client.post(
            "/webhooks/subscribe",
            json={"url": "https://example.com/hook", "secret": "super-secret-value", "events": ["case.anchored"]},
            headers=headers,
        )
        assert res_post.status_code == 201
        created = res_post.json()
        assert created["secret"] == "super-secret-value"

        res_get = client.get("/webhooks", headers=headers)
        assert res_get.status_code == 200
        hooks = res_get.json()
        assert len(hooks) == 1
        assert "secret" not in hooks[0]
        assert "encrypted_secret" not in hooks[0]
        assert hooks[0]["secret_redacted"] is True


def test_refresh_token_reuse_revokes_family():
    """Second use of a rotated refresh token triggers family-wide revocation."""
    from shared.auth import (
        create_refresh_token,
        decode_refresh_token,
        is_family_revoked,
        rotate_refresh_token,
    )
    from fastapi import HTTPException

    uid = str(uuid4())
    rt1 = create_refresh_token(uid)
    td1 = decode_refresh_token(rt1)
    fam = rotate_refresh_token(td1)

    rt2 = create_refresh_token(uid, family_id=fam)
    # Replaying rt1 revokes the entire family
    with pytest.raises(HTTPException) as exc:
        rotate_refresh_token(td1)
    assert exc.value.status_code == 401
    assert is_family_revoked(fam) is True

    # New child rt2 in the same family is now rejected too
    with pytest.raises(HTTPException) as exc2:
        decode_refresh_token(rt2)
    assert exc2.value.status_code == 401


def test_redis_revocation_fails_closed_when_unreachable(monkeypatch):
    """If REDIS_URL is set to an unreachable endpoint, revocation checks fail closed."""
    from shared.auth import is_token_revoked, revoke_token
    from fastapi import HTTPException

    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    assert is_token_revoked("unseen-jti") is True
    with pytest.raises(HTTPException) as exc:
        revoke_token("some-jti")
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_case_engine_owner_protection_and_invite_single_use(monkeypatch):
    """import_case needs SUPERVISOR+; last OWNER & self-deactivation refused; single-use INVITE_TOKEN."""
    monkeypatch.setenv("EOA_DEV_SQLITE", "1")
    monkeypatch.setenv("ENVIRONMENT", "development")
    from sqlalchemy import delete
    from services.case_engine.db import User, SessionLocal, create_tables
    from shared.auth import Role, create_access_token, hash_password

    await create_tables()
    async with SessionLocal() as db:
        await db.execute(delete(User))
        sole_owner = User(
            email=f"sole_owner_{uuid4().hex[:6]}@test.local",
            hashed_password=hash_password("StrongPassword123!"),
            role=Role.OWNER.value,
            is_active=True,
        )
        db.add(sole_owner)
        await db.commit()
        await db.refresh(sole_owner)
        owner_id = str(sole_owner.user_id)
        owner_email = sole_owner.email

    app = _load_case_engine_app()
    inv_tok = create_access_token(str(uuid4()), Role.INVESTIGATOR.value, "inv@test.local")
    owner_tok = create_access_token(owner_id, Role.OWNER.value, owner_email)
    owner_headers = {"Authorization": f"Bearer {owner_tok}"}

    with TestClient(app) as client:
        r_imp = client.post(
            "/cases/import",
            files={"file": ("pkg.zip", b"not-a-zip", "application/zip")},
            headers={"Authorization": f"Bearer {inv_tok}"},
        )
        assert r_imp.status_code == 403

        # Self-deactivation & self-deletion refused
        r_self = client.patch(
            f"/users/{owner_id}",
            json={"is_active": False},
            headers=owner_headers,
        )
        assert r_self.status_code == 400
        r_del = client.delete(f"/users/{owner_id}", headers=owner_headers)
        assert r_del.status_code == 400

        # Second owner cannot demote or deactivate sole other active OWNER if there is only one active
        second_owner_tok = create_access_token(str(uuid4()), Role.OWNER.value, "other_owner@test.local")
        r_demote_last = client.patch(
            f"/users/{owner_id}",
            json={"role": "VIEWER"},
            headers={"Authorization": f"Bearer {second_owner_tok}"},
        )
        assert r_demote_last.status_code == 400

    # Production single-use INVITE_TOKEN check (with valid production runtime config)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("INVITE_TOKEN", "one-time-invite-secret-token")
    monkeypatch.setenv("REDIS_URL", "redis://:prodpass@redis:6379/0")
    monkeypatch.setenv("JWT_SECRET", "prod-jwt-secret-key-minimum-32-chars-alpha")
    monkeypatch.setenv("JWT_REFRESH_SECRET", "prod-refresh-secret-key-minimum-32-chars-beta")
    monkeypatch.setenv("CORS_ORIGINS", "https://eob.example.com")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.0.0.0/8")

    # Mock redis module cleanly for single-use invite NX check in unit test
    import sys
    import types

    seen_keys: set[str] = set()

    class _FakeRedis:
        def set(self, k, v, ex=None, nx=False):
            if nx and k in seen_keys:
                return False
            seen_keys.add(k)
            return True

    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *a, **kw: _FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    with TestClient(app) as client:
        r_bad = client.post(
            "/auth/register",
            json={"email": f"u1_{uuid4().hex[:6]}@test.local", "password": "StrongPassword123!", "invite_token": "wrong"},
        )
        assert r_bad.status_code == 403

        r_ok = client.post(
            "/auth/register",
            json={"email": f"u1_{uuid4().hex[:6]}@test.local", "password": "StrongPassword123!", "invite_token": "one-time-invite-secret-token"},
        )
        assert r_ok.status_code == 201

        # Second use of the same invite token must be rejected
        r_reuse = client.post(
            "/auth/register",
            json={"email": f"u2_{uuid4().hex[:6]}@test.local", "password": "StrongPassword123!", "invite_token": "one-time-invite-secret-token"},
        )
        assert r_reuse.status_code == 403


def test_rate_limit_keys_on_user_sub_and_trusted_proxy_cidr(monkeypatch):
    """Rate limit identifies verified user.sub (not token prefix) and only trusts configured proxy CIDRs."""
    from shared.auth import Role, create_access_token
    from shared.middleware import RateLimitMiddleware

    app = FastAPI()
    rl = RateLimitMiddleware(app, requests_per_minute=2)

    uid = str(uuid4())
    t1 = create_access_token(uid, Role.INVESTIGATOR.value, "a@b.c")
    req_with_tok = type("Req", (), {"headers": {"Authorization": f"Bearer {t1}"}, "client": type("C", (), {"host": "10.1.2.3"})()})()
    assert rl._resolve_client_id(req_with_tok) == f"user:{uid}"

    # Without trusted proxy CIDR, X-Forwarded-For is ignored
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)
    req_xff = type("Req", (), {"headers": {"x-forwarded-for": "1.2.3.4"}, "client": type("C", (), {"host": "10.1.2.3"})()})()
    assert rl._resolve_client_id(req_xff) == "ip:10.1.2.3"

    # With matching trusted CIDR, X-Forwarded-For is honored
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
    assert rl._resolve_client_id(req_xff) == "ip:1.2.3.4"


def test_production_startup_guards_fail_fast(monkeypatch):
    """validate_production_config must reject missing/weak secrets, REDIS_URL, CORS_ORIGINS, or TRUSTED_PROXY_CIDRS."""
    import pytest
    from fastapi.testclient import TestClient
    from services.chaineye.main import app as chaineye_app
    from shared.runtime_config import validate_production_config

    base_env = {
        "ENVIRONMENT": "production",
        "JWT_SECRET": "a" * 8 + "bcdefghijklmnopqrstuvwxyz0123456789",
        "JWT_REFRESH_SECRET": "b" * 8 + "cdefghijklmnopqrstuvwxyz01234567890",
        "INVITE_TOKEN": "strong-invite-token-value-1234",
        "REDIS_URL": "redis://:secret@redis:6379/0",
        "CORS_ORIGINS": "https://eob.example.com",
        "TRUSTED_PROXY_CIDRS": "10.0.0.0/8",
    }
    for k, v in base_env.items():
        monkeypatch.setenv(k, v)

    validate_production_config("test-service")

    for bad_key, bad_val in [
        ("REDIS_URL", ""),
        ("JWT_SECRET", "changeme"),
        ("JWT_REFRESH_SECRET", base_env["JWT_SECRET"]),
        ("INVITE_TOKEN", ""),
        ("CORS_ORIGINS", "*"),
        ("TRUSTED_PROXY_CIDRS", ""),
        ("TRUSTED_PROXY_CIDRS", "not-a-cidr"),
    ]:
        for k, v in base_env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv(bad_key, bad_val)
        with pytest.raises(RuntimeError):
            validate_production_config("test-service")

    for k, v in base_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("REDIS_URL", "")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        with TestClient(chaineye_app):
            pass

