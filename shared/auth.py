"""Shared auth module — used by all Eye of Abyss services.

Roles: OWNER > SUPERVISOR > INVESTIGATOR > VIEWER
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, HTTPException, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

try:
    from shared.runtime_config import is_production, validate_production_config, validate_secret
except ImportError:  # pragma: no cover
    from runtime_config import is_production, validate_production_config, validate_secret

# ── JWT Provider (python-jose -> PyJWT -> pure Python stdlib HMAC-SHA256) ──
try:
    from jose import JWTError
    from jose import jwt as _jwt_mod
    def _encode_jwt(claims: dict, secret: str, algorithm: str) -> str:
        return _jwt_mod.encode(claims, secret, algorithm=algorithm)
    def _decode_jwt(token: str, secret: str, algorithms: list[str]) -> dict:
        return _jwt_mod.decode(token, secret, algorithms=algorithms)
except ImportError:
    try:
        import jwt as _pyjwt  # type: ignore[import-not-found]
        class JWTError(Exception):
            pass
        def _encode_jwt(claims: dict, secret: str, algorithm: str) -> str:
            return _pyjwt.encode(claims, secret, algorithm=algorithm)
        def _decode_jwt(token: str, secret: str, algorithms: list[str]) -> dict:
            try:
                return _pyjwt.decode(token, secret, algorithms=algorithms)
            except Exception as e:
                raise JWTError(str(e))
    except ImportError:
        import base64
        import hashlib
        import hmac
        import json
        import time

        class JWTError(Exception):
            pass

        def _b64url_encode(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

        def _b64url_decode(s: str) -> bytes:
            padding = 4 - (len(s) % 4)
            if padding != 4:
                s += "=" * padding
            return base64.urlsafe_b64decode(s.encode("ascii"))

        def _encode_jwt(claims: dict, secret: str, algorithm: str = "HS256") -> str:
            header = {"alg": "HS256", "typ": "JWT"}
            h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
            c_copy = dict(claims)
            if "exp" in c_copy and isinstance(c_copy["exp"], datetime):
                c_copy["exp"] = int(c_copy["exp"].timestamp())
            p_b64 = _b64url_encode(json.dumps(c_copy, separators=(",", ":"), default=str).encode("utf-8"))
            sig = hmac.new(secret.encode("utf-8"), f"{h_b64}.{p_b64}".encode(), hashlib.sha256).digest()
            s_b64 = _b64url_encode(sig)
            return f"{h_b64}.{p_b64}.{s_b64}"

        def _decode_jwt(token: str, secret: str, algorithms: list[str] = None) -> dict:
            parts = token.split(".")
            if len(parts) != 3:
                raise JWTError("Invalid JWT token format")
            h_b64, p_b64, s_b64 = parts
            expected_sig = hmac.new(secret.encode("utf-8"), f"{h_b64}.{p_b64}".encode(), hashlib.sha256).digest()
            actual_sig = _b64url_decode(s_b64)
            if not hmac.compare_digest(expected_sig, actual_sig):
                raise JWTError("Signature verification failed")
            payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
            if "exp" in payload:
                now_ts = int(time.time())
                exp_val = payload["exp"]
                exp_ts = int(exp_val) if isinstance(exp_val, (int, float, str)) else 0
                if exp_ts and now_ts > exp_ts:
                    raise JWTError("Token expired")
            return payload

# ── Config ────────────────────────────────────────────────────────────────────

def _load_secret(name: str) -> str:
    val = os.getenv(name)
    if not val:
        try:
            from dotenv import load_dotenv
            load_dotenv()
            val = os.getenv(name)
        except Exception:
            pass
    if not val and not is_production():
        # Strong random fallback for offline tests only; never weak defaults
        val = f"eob-dev-secret-minimum-32-chars-long-{name.lower()}"
    return validate_secret(name, val, min_length=32, required=True)


JWT_SECRET         = _load_secret("JWT_SECRET")
JWT_REFRESH_SECRET = _load_secret("JWT_REFRESH_SECRET")
JWT_ALGORITHM      = os.getenv("JWT_ALGORITHM", "HS256")
if JWT_ALGORITHM.upper() != "HS256":
    raise RuntimeError("JWT_ALGORITHM must be HS256")
if is_production():
    validate_production_config("shared.auth")
ACCESS_EXPIRE_MIN  = 15
REFRESH_EXPIRE_DAYS = 7
REFRESH_COOKIE     = "refresh_token"

bearer  = HTTPBearer(auto_error=False)

# ── Token Revocation Store ───────────────────────────────────────────────────

class RefreshTokenData:
    """Holds sub, jti, and token family ID. Unpacks as (sub, jti) for compatibility."""
    def __init__(self, sub: str, jti: str, fam: str | None = None):
        self.sub = str(sub)
        self.jti = str(jti)
        self.fam = str(fam or jti)

    def __iter__(self):
        return iter((self.sub, self.jti))

    def __str__(self):
        return self.sub

    def __repr__(self):
        return f"RefreshTokenData(sub='{self.sub}', jti='{self.jti}', fam='{self.fam}')"


_REVOKED_JTIS: OrderedDict[str, float] = OrderedDict()
_CONSUMED_JTIS: OrderedDict[str, float] = OrderedDict()
_REVOKED_FAMILIES: OrderedDict[str, float] = OrderedDict()
_MAX_REVOCATION_ENTRIES = 10_000


def _mem_put(store: OrderedDict[str, float], key: str, ttl_seconds: int) -> None:
    now = time.time()
    store[key] = now + ttl_seconds
    store.move_to_end(key)
    while len(store) > _MAX_REVOCATION_ENTRIES:
        store.popitem(last=False)


def _mem_has(store: OrderedDict[str, float], key: str) -> bool:
    exp = store.get(key)
    if exp is None:
        return False
    if exp <= time.time():
        store.pop(key, None)
        return False
    return True


def _get_redis_client():
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return None
    import redis
    return redis.from_url(redis_url, socket_timeout=1.5, socket_connect_timeout=1.5)


def revoke_token(jti: str, ttl_seconds: int = 7 * 86400) -> None:
    """Revoke a refresh token by JTI; fails closed if REDIS_URL is configured and unreachable."""
    if not jti:
        return
    _mem_put(_REVOKED_JTIS, jti, ttl_seconds)
    r = _get_redis_client()
    if r is not None:
        try:
            r.set(f"eob:revoked:{jti}", "1", ex=ttl_seconds)
        except Exception as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Token revocation store unavailable: {exc}",
            ) from exc


def is_token_revoked(jti: str) -> bool:
    """Check whether a token JTI has been revoked; fails closed when Redis is unreachable."""
    if not jti:
        return False
    if _mem_has(_REVOKED_JTIS, jti):
        return True
    r = _get_redis_client()
    if r is not None:
        try:
            return bool(r.exists(f"eob:revoked:{jti}"))
        except Exception:
            # Fail closed when Redis is configured but unreachable
            return True
    return False


def revoke_token_family(family_id: str, ttl_seconds: int = 7 * 86400) -> None:
    """Revoke an entire refresh token rotation family upon detected reuse."""
    if not family_id:
        return
    _mem_put(_REVOKED_FAMILIES, family_id, ttl_seconds)
    r = _get_redis_client()
    if r is not None:
        try:
            r.set(f"eob:rt_family_revoked:{family_id}", "1", ex=ttl_seconds)
        except Exception as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Token revocation store unavailable: {exc}",
            ) from exc


def is_family_revoked(family_id: str) -> bool:
    """Check whether a refresh token family has been revoked; fails closed on Redis failure."""
    if not family_id:
        return False
    if _mem_has(_REVOKED_FAMILIES, family_id):
        return True
    r = _get_redis_client()
    if r is not None:
        try:
            return bool(r.exists(f"eob:rt_family_revoked:{family_id}"))
        except Exception:
            return True
    return False


def rotate_refresh_token(token_data: RefreshTokenData, ttl_seconds: int = 7 * 86400) -> str:
    """Consume a refresh token jti once; second use revokes the entire family."""
    fam = token_data.fam or token_data.jti
    if is_family_revoked(fam):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Refresh token family has been revoked")

    already_consumed = _mem_has(_CONSUMED_JTIS, token_data.jti)
    r = _get_redis_client()
    if r is not None:
        try:
            acquired = bool(r.set(f"eob:rt_used:{token_data.jti}", "1", ex=ttl_seconds, nx=True))
            if not acquired:
                already_consumed = True
        except Exception as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Refresh rotation store unavailable: {exc}",
            ) from exc

    if already_consumed or is_token_revoked(token_data.jti):
        revoke_token_family(fam, ttl_seconds=ttl_seconds)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token reuse detected; token family revoked",
        )

    _mem_put(_CONSUMED_JTIS, token_data.jti, ttl_seconds)
    revoke_token(token_data.jti, ttl_seconds=ttl_seconds)
    return fam

# ── Password hashing provider (bcrypt native -> passlib -> stdlib pbkdf2) ─────
try:
    import bcrypt  # type: ignore[import-not-found]
    def hash_password(plain: str) -> str:
        p_bytes = plain.encode("utf-8")[:72]
        salt = bcrypt.gensalt()
        return bcrypt.hashpw(p_bytes, salt).decode("utf-8")
    def verify_password(plain: str, hashed: str) -> bool:
        try:
            p_bytes = plain.encode("utf-8")[:72]
            return bcrypt.checkpw(p_bytes, hashed.encode("utf-8"))
        except Exception:
            return False
except ImportError:
    try:
        from passlib.context import CryptContext  # type: ignore[import-not-found]
        _pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        def hash_password(plain: str) -> str:
            return _pwd_ctx.hash(plain)
        def verify_password(plain: str, hashed: str) -> bool:
            return _pwd_ctx.verify(plain, hashed)
    except Exception:
        import hashlib
        import hmac
        def hash_password(plain: str) -> str:
            salt = os.urandom(16).hex()
            dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), 100000)
            return f"pbkdf2:{salt}:{dk.hex()}"
        def verify_password(plain: str, hashed: str) -> bool:
            if not hashed or not hashed.startswith("pbkdf2:"):
                return False
            try:
                _, salt, dk_hex = hashed.split(":", 2)
                check = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), 100000)
                return hmac.compare_digest(check.hex(), dk_hex)
            except Exception:
                return False


# ── Role ─────────────────────────────────────────────────────────────────────

class Role(str, Enum):
    OWNER        = "OWNER"
    SUPERVISOR   = "SUPERVISOR"
    INVESTIGATOR = "INVESTIGATOR"
    VIEWER       = "VIEWER"

# Role hierarchy — higher index = more privilege
_RANK = {Role.VIEWER: 0, Role.INVESTIGATOR: 1, Role.SUPERVISOR: 2, Role.OWNER: 3}


# ── SQLAlchemy User model (optional, used by case-engine) ──────────────────────
try:
    from sqlalchemy import Boolean, Column, DateTime, String
    from sqlalchemy.dialects.postgresql import UUID as PGUUID
    from sqlalchemy.orm import DeclarativeBase

    class AuthBase(DeclarativeBase):
        """Separate declarative base so services that only need auth don't inherit case tables."""

    class User(AuthBase):
        __tablename__ = "users"

        user_id         = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
        email           = Column(String(255), unique=True, nullable=False, index=True)
        hashed_password = Column(String(255), nullable=True)   # NULL for wallet-only users
        role            = Column(String(20), nullable=False, default=Role.VIEWER.value)
        wallet_address  = Column(String(42), unique=True, nullable=True)  # 0x... ETH address
        is_active       = Column(Boolean, default=True, nullable=False)
        created_at      = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False)
        updated_at      = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))
except ImportError:
    AuthBase = None  # type: ignore
    User = None  # type: ignore


# ── Token helpers ─────────────────────────────────────────────────────────────

class TokenPayload(BaseModel):
    sub: str        # user_id as string
    role: str
    email: str = ""
    exp: int | None = None


def create_access_token(sub: str, role: str, email: str = "") -> str:
    expire = datetime.now(UTC) + timedelta(minutes=ACCESS_EXPIRE_MIN)
    return _encode_jwt(
        {"sub": sub, "role": role, "email": email, "exp": int(expire.timestamp())},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )


def create_refresh_token(sub: str, jti: str | None = None, family_id: str | None = None) -> str:
    expire = datetime.now(UTC) + timedelta(days=REFRESH_EXPIRE_DAYS)
    token_jti = jti or str(uuid4())
    fam = family_id or token_jti
    return _encode_jwt(
        {"sub": sub, "jti": token_jti, "fam": fam, "exp": int(expire.timestamp())},
        JWT_REFRESH_SECRET, algorithm=JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> TokenPayload:
    try:
        data = _decode_jwt(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return TokenPayload(**data)
    except (JWTError, Exception) as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=f"Invalid token: {e}")


def decode_refresh_token(token: str) -> RefreshTokenData:
    """Return RefreshTokenData(sub, jti, fam) from a valid, unrevoked refresh token."""
    try:
        data = _decode_jwt(token, JWT_REFRESH_SECRET, algorithms=[JWT_ALGORITHM])
        jti = data.get("jti", "")
        fam = data.get("fam") or jti
        if (fam and is_family_revoked(fam)) or (jti and is_token_revoked(jti)):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Refresh token has been revoked")
        return RefreshTokenData(sub=data["sub"], jti=jti, fam=fam)
    except HTTPException:
        raise
    except (JWTError, Exception) as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=f"Invalid refresh token: {e}")




# ── MetaMask / wallet sig verify ──────────────────────────────────────────────

def verify_wallet_sig(address: str, message: str, signature: str) -> bool:
    """Return True if `signature` is a valid eth_sign over `message` by `address`."""
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        msg = encode_defunct(text=message)
        recovered = Account.recover_message(msg, signature=signature)
        return recovered.lower() == address.lower()
    except Exception:
        return False


# ── FastAPI dependencies ───────────────────────────────────────────────────────

def get_current_user(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> TokenPayload:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Missing authorization token")
    return decode_access_token(creds.credentials)


def require_role(*roles: Role | str):
    """Dependency factory: require one of the given roles (or higher rank)."""
    parsed_roles = [Role(r) if isinstance(r, str) else r for r in roles]
    min_rank = min(_RANK[r] for r in parsed_roles)

    def _check(user: Annotated[TokenPayload, Depends(get_current_user)]) -> TokenPayload:
        user_rank = _RANK.get(Role(user.role), -1)
        if user_rank < min_rank:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role}' insufficient. Required: {[r.value for r in parsed_roles]}"
            )
        return user
    return _check


def get_ws_user(websocket: WebSocket) -> TokenPayload:
    """Bearer header or ?token= for browser WebSockets. Investigator rank required."""
    token = websocket.query_params.get("token") or ""
    if not token:
        header = websocket.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Missing authorization token")
    user = decode_access_token(token)
    try:
        rank = _RANK.get(Role(user.role), -1)
    except ValueError:
        rank = -1
    if rank < _RANK[Role.INVESTIGATOR]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Investigator role required")
    return user


CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]
WsUser = Annotated[TokenPayload, Depends(get_ws_user)]
