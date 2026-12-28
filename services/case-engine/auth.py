"""Auth router for Case Engine — /auth/* endpoints + FastAPI dependencies.

Delegates crypto to shared.auth; stores users in PostgreSQL via db.User.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import OrderedDict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from services.case_engine.db import AuditLog, User, get_db

# shared is on PYTHONPATH in all containers
from shared.auth import (
    Role,
    TokenPayload,
    bearer,
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
    get_current_user,
    hash_password,
    require_role,
    revoke_token,
    rotate_refresh_token,
    verify_password,
    verify_wallet_sig,
)
from shared.runtime_config import is_production
from shared.schemas import (
    LoginRequest,
    RegisterRequest,
    TokenResponse,
    UpdateUserRequest,
    UserResponse,
    WalletLoginRequest,
)

DB          = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE  = "refresh_token"
COOKIE_MAX_AGE  = 7 * 24 * 3600   # 7 days in seconds


# ── Helpers ───────────────────────────────────────────────────────────────────

def _set_refresh_cookie(response: Response, token: str) -> None:
    # Always Secure + HttpOnly + SameSite=Strict in production
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=token,
        httponly=True,
        secure=is_production() or os.getenv("COOKIE_SECURE", "0") == "1",
        samesite="strict" if is_production() else "lax",
        max_age=COOKIE_MAX_AGE,
        path="/",
    )


def _user_response(u: User) -> UserResponse:
    return UserResponse(
        user_id=u.user_id,
        email=u.email,
        role=u.role,
        wallet_address=u.wallet_address,
        is_active=u.is_active,
        created_at=u.created_at,
    )


async def _log(db: AsyncSession, actor: str, action: str, detail: dict = None, case_id=None):
    db.add(AuditLog(actor=actor, action=action, detail=detail or {}, case_id=case_id))
    await db.commit()


_USED_INVITE_TOKENS: OrderedDict[str, float] = OrderedDict()
_INVITE_TTL_SECONDS = 30 * 86400


def _consume_invite_token(provided: str, expected: str) -> None:
    """Verify INVITE_TOKEN in constant time and enforce single-use via Redis SETNX + TTL."""
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="Valid invite token required for registration",
        )
    tok_digest = hashlib.sha256(provided.encode("utf-8")).hexdigest()
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        try:
            import redis
            r = redis.from_url(redis_url, socket_timeout=1.5, socket_connect_timeout=1.5)
            acquired = bool(r.set(f"eob:invite:{tok_digest}", "1", ex=_INVITE_TTL_SECONDS, nx=True))
            if not acquired:
                raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Invite token has already been used")
            return
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Invite verification store unavailable: {exc}",
            ) from exc

    now = time.time()
    exp = _USED_INVITE_TOKENS.get(tok_digest)
    if exp is not None and exp > now:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Invite token has already been used")
    _USED_INVITE_TOKENS[tok_digest] = now + _INVITE_TTL_SECONDS
    _USED_INVITE_TOKENS.move_to_end(tok_digest)
    while len(_USED_INVITE_TOKENS) > 1024:
        _USED_INVITE_TOKENS.popitem(last=False)


# ── Register ──────────────────────────────────────────────────────────────────

@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    response: Response,
    db: DB,
    caller_creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
):
    # Production invite token enforcement: registration must be disabled or require single-use invite token
    if is_production():
        invite_token = os.getenv("INVITE_TOKEN", "").strip()
        if not invite_token:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail="Registration is disabled in production. Accounts must be provisioned by an administrator.",
            )
        _consume_invite_token(body.invite_token or "", invite_token)

    existing = await db.scalar(select(User).where(User.email == body.email))
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Email already registered")

    # Enforce role hierarchy: only an existing OWNER can create OWNER or SUPERVISOR accounts
    is_caller_owner = False
    if caller_creds and caller_creds.credentials:
        try:
            caller_payload = decode_access_token(caller_creds.credentials)
            is_caller_owner = caller_payload.role == Role.OWNER.value
        except Exception:
            pass

    owner_count = await db.scalar(select(func.count(User.user_id)).where(User.role == Role.OWNER.value))
    if (owner_count == 0 or owner_count is None) and not is_production():
        # First-ever user in an empty development database becomes OWNER
        role = Role.OWNER.value
    elif body.role in (Role.OWNER.value, Role.SUPERVISOR.value):
        if not is_caller_owner:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail="Only an authenticated OWNER can create SUPERVISOR or OWNER accounts",
            )
        role = body.role
    else:
        role = body.role if body.role in (Role.INVESTIGATOR.value, Role.VIEWER.value) else Role.INVESTIGATOR.value

    user = User(email=body.email, hashed_password=hash_password(body.password), role=role)
    db.add(user)
    await db.commit()
    await db.refresh(user)

    access  = create_access_token(str(user.user_id), user.role, user.email)
    refresh = create_refresh_token(str(user.user_id))
    _set_refresh_cookie(response, refresh)
    await _log(db, user.email, "REGISTER", {"role": role})
    return TokenResponse(access_token=access)


# ── Login ─────────────────────────────────────────────────────────────────────

@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, response: Response, db: DB):
    user = await db.scalar(select(User).where(User.email == body.email))
    if not user or not user.hashed_password or not verify_password(body.password, user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    if not user.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Account deactivated")

    access  = create_access_token(str(user.user_id), user.role, user.email)
    refresh = create_refresh_token(str(user.user_id))
    _set_refresh_cookie(response, refresh)
    await _log(db, user.email, "LOGIN")
    return TokenResponse(access_token=access)


# ── Wallet Login ──────────────────────────────────────────────────────────────

@router.post("/wallet-login", response_model=TokenResponse)
async def wallet_login(body: WalletLoginRequest, response: Response, db: DB):
    if not verify_wallet_sig(body.wallet_address, body.message, body.signature):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid wallet signature")

    user = await db.scalar(select(User).where(User.wallet_address == body.wallet_address.lower()))
    if not user:
        if is_production() or os.getenv("ALLOW_WALLET_AUTOREGISTER", "0") != "1":
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail="Wallet address is not registered. Please contact an administrator.",
            )
        # Auto-create wallet-only account as INVESTIGATOR when permitted
        user = User(
            email=f"{body.wallet_address.lower()}@wallet.local",
            wallet_address=body.wallet_address.lower(),
            role=Role.INVESTIGATOR.value,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    if not user.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Account deactivated")

    access  = create_access_token(str(user.user_id), user.role, user.email)
    refresh = create_refresh_token(str(user.user_id))
    _set_refresh_cookie(response, refresh)
    return TokenResponse(access_token=access)


# ── Refresh with Rotation and Revocation ──────────────────────────────────────

@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(response: Response, db: DB, refresh: str | None = Cookie(default=None, alias=REFRESH_COOKIE)):
    if not refresh:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="No refresh token")
    token_data = decode_refresh_token(refresh)
    user_id = token_data.sub

    # Single-use rotation with family-wide revocation on reuse
    fam = rotate_refresh_token(token_data)

    user = await db.get(User, UUID(user_id))
    if not user or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="User not found or deactivated")

    access      = create_access_token(str(user.user_id), user.role, user.email)
    new_refresh = create_refresh_token(str(user.user_id), family_id=fam)
    _set_refresh_cookie(response, new_refresh)
    return TokenResponse(access_token=access)


# ── Logout ────────────────────────────────────────────────────────────────────

@router.post("/logout")
async def logout(response: Response, refresh: str | None = Cookie(default=None, alias=REFRESH_COOKIE)):
    if refresh:
        try:
            token_data = decode_refresh_token(refresh)
            revoke_token(token_data.jti)
        except Exception:
            pass
    response.delete_cookie(REFRESH_COOKIE, path="/")
    return {"detail": "Logged out"}


# ── User management (OWNER only) ──────────────────────────────────────────────

users_router = APIRouter(prefix="/users", tags=["users"])


@users_router.get("", response_model=list[UserResponse])
async def list_users(
    db: DB,
    _: Annotated[TokenPayload, Depends(require_role(Role.OWNER))],
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    result = await db.execute(select(User).order_by(User.created_at.desc()).limit(limit).offset(offset))
    return [_user_response(u) for u in result.scalars().all()]


@users_router.get("/{user_id}", response_model=UserResponse)
async def get_user(user_id: UUID, db: DB, _: Annotated[TokenPayload, Depends(require_role(Role.OWNER))]):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found")
    return _user_response(user)


async def _active_owner_count(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count(User.user_id)).where(
            User.role == Role.OWNER.value,
            User.is_active.is_(True),
        )
    )
    return int(count or 0)


@users_router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: UUID,
    body: UpdateUserRequest,
    db: DB,
    caller: Annotated[TokenPayload, Depends(require_role(Role.OWNER))],
):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found")
    if str(user.user_id) == caller.sub and body.is_active is False:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate your own account")

    will_demote_owner = (
        user.role == Role.OWNER.value
        and body.role is not None
        and body.role != Role.OWNER.value
    )
    will_deactivate_owner = (
        user.role == Role.OWNER.value
        and user.is_active
        and body.is_active is False
    )
    if (will_demote_owner or will_deactivate_owner) and await _active_owner_count(db) <= 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote or deactivate the last active OWNER",
        )

    if body.role is not None:
        user.role = body.role
    if body.is_active is not None:
        user.is_active = body.is_active
    await db.commit()
    await db.refresh(user)
    await _log(db, caller.email, "UPDATE_USER", {"target": str(user_id), "changes": body.model_dump(exclude_none=True)})
    return _user_response(user)


@users_router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: UUID,
    db: DB,
    caller: Annotated[TokenPayload, Depends(require_role(Role.OWNER))],
):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found")
    if str(user.user_id) == caller.sub:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate or delete your own account")
    if user.role == Role.OWNER.value and user.is_active and await _active_owner_count(db) <= 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete the last active OWNER",
        )
    await db.delete(user)
    await db.commit()
    await _log(db, caller.email, "DELETE_USER", {"target": str(user_id)})
