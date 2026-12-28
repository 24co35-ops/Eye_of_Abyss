"""Single source of truth for canonical evidence JSON serialization and SHA-256 hashing."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

CANONICALIZATION_VERSION = "evidence-v1"
_CUSTODY_EXCLUDED_FIELDS = frozenset({"hash_sha256", "chain_anchor", "ipfs_cid", "cross_signals"})


def _to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return _to_utc_iso(obj)
    if isinstance(obj, UUID):
        return str(obj)
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if hasattr(obj, "dict"):
        return obj.dict()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _to_plain_dict(data: Any) -> dict[str, Any]:
    if hasattr(data, "model_dump"):
        raw = data.model_dump(mode="json")
    elif hasattr(data, "dict"):
        raw = data.dict()
    elif isinstance(data, dict):
        raw = dict(data)
    else:
        raise TypeError(f"Unsupported evidence type: {type(data).__name__}")
    return {k: v for k, v in raw.items() if k not in _CUSTODY_EXCLUDED_FIELDS}


def serialize_canonical_json(data: Any) -> bytes:
    """Serialize evidence payload to compact sorted UTF-8 JSON under evidence-v1."""
    clean = _to_plain_dict(data)
    return json.dumps(
        clean,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    ).encode("utf-8")


def canonical_sha256_digest(data: Any) -> tuple[str, bytes]:
    """Compute canonical SHA-256; return ('0x' + hex, raw 32-byte digest)."""
    raw = serialize_canonical_json(data)
    digest = hashlib.sha256(raw).digest()
    return "0x" + digest.hex(), digest


def canonical_sha256(data: Any) -> str:
    """Compute 0x-prefixed canonical SHA-256 hex digest under evidence-v1."""
    hex_str, _ = canonical_sha256_digest(data)
    return hex_str


def evidence_to_canonical_dict(ev: Any, include_custody: bool = True) -> dict[str, Any]:
    """Normalize an ORM Evidence row or mapping into the exact canonical evidence dict."""
    if isinstance(ev, dict):
        src = ev
        get = src.get
    else:
        def get(k: str, default: Any = None) -> Any:
            return getattr(ev, k, default)

    def _fmt_dt(val: Any) -> str | None:
        if val is None:
            return None
        if isinstance(val, datetime):
            return _to_utc_iso(val)
        return str(val)

    prov = get("provenance")
    if prov is not None and hasattr(prov, "model_dump"):
        prov = prov.model_dump(mode="json")

    artifacts = get("artifacts") or []
    norm_artifacts = [
        a.model_dump(mode="json") if hasattr(a, "model_dump") else dict(a)
        for a in artifacts
    ]

    record: dict[str, Any] = {
        "evidence_id": str(get("evidence_id")),
        "case_id": str(get("case_id")) if get("case_id") is not None else None,
        "module_id": get("module_id"),
        "created_at": _fmt_dt(get("created_at")),
        "created_by": get("created_by") or "SYSTEM",
        "verdict": get("verdict") or "",
        "verdict_code": get("verdict_code") or "",
        "confidence": get("confidence"),
        "confidence_tier": get("confidence_tier") or "unknown",
        "payload": get("payload") or {},
        "artifacts": norm_artifacts,
        "provenance": prov or {},
        "canonicalization_version": get("canonicalization_version") or CANONICALIZATION_VERSION,
        "submitted_by": get("submitted_by") or "SYSTEM",
        "submitted_at": _fmt_dt(get("submitted_at")),
    }
    if include_custody:
        record["hash_sha256"] = get("hash_sha256") or ""
        record["chain_anchor"] = get("chain_anchor")
        record["ipfs_cid"] = get("ipfs_cid")
    return record

