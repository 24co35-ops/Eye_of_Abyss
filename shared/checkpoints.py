"""Signed/checksummed ML checkpoint manifest verification.

Every configured ML checkpoint (VOICEGUARD_SPOOF_MODEL, VOICEGUARD_ECAPA_WEIGHTS,
CHAIN_EYE_GNN_WEIGHTS) must carry a matching `.manifest.json` with its SHA-256
digest before loading weights. Unsigned, missing, or tampered checkpoints are
rejected so callers fall back cleanly to heuristic mode (`confidence: null`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CheckpointVerification:
    ok: bool
    model_hash: str
    reason: str
    manifest: dict[str, Any] | None = None


def compute_target_sha256(target: Path) -> str:
    """Compute canonical SHA-256 hex digest for a checkpoint file or directory tree."""
    if target.is_file():
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    if target.is_dir():
        h = hashlib.sha256()
        files = sorted(
            p for p in target.rglob("*")
            if p.is_file() and p.name not in {"manifest.json", f"{target.name}.manifest.json"}
        )
        if not files:
            raise ValueError(f"Checkpoint directory is empty: {target}")
        for p in files:
            rel = p.relative_to(target).as_posix()
            file_h = hashlib.sha256(p.read_bytes()).hexdigest()
            h.update(f"{rel}:{file_h}\n".encode("utf-8"))
        return h.hexdigest()

    raise FileNotFoundError(f"Checkpoint path does not exist: {target}")


def manifest_path_for(target: Path) -> Path:
    if target.is_dir():
        inside = target / "manifest.json"
        if inside.is_file():
            return inside
    return Path(f"{target}.manifest.json")


def write_checkpoint_manifest(
    target: Path,
    *,
    model_id: str,
    version: str = "1.0.0",
    metrics: dict[str, Any] | None = None,
) -> Path:
    """Create a `.manifest.json` alongside a checkpoint file or directory."""
    p = Path(target)
    digest = compute_target_sha256(p)
    payload = {
        "schema": "eob-checkpoint-manifest-v1",
        "model_id": model_id,
        "version": version,
        "sha256": digest,
        "metrics": metrics or {},
    }
    mpath = manifest_path_for(p)
    mpath.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return mpath


def verify_checkpoint(target: str | Path) -> CheckpointVerification:
    """Verify existence, manifest schema, and SHA-256 checksum for a checkpoint."""
    raw = str(target).strip()
    if not raw:
        return CheckpointVerification(False, "none", "checkpoint path not configured")

    p = Path(raw)
    if not p.exists():
        return CheckpointVerification(False, "none", f"unsigned or missing local checkpoint: {raw}")

    mpath = manifest_path_for(p)
    if not mpath.is_file():
        return CheckpointVerification(False, "none", f"missing checkpoint manifest: {mpath.name}")

    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return CheckpointVerification(False, "none", f"unreadable manifest {mpath.name}: {exc}")

    expected = str(data.get("sha256", "")).removeprefix("sha256:").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        return CheckpointVerification(False, "none", f"malformed sha256 in {mpath.name}")

    try:
        actual = compute_target_sha256(p)
    except (OSError, ValueError) as exc:
        return CheckpointVerification(False, "none", f"checkpoint read failed: {exc}")

    if not hmac.compare_digest(actual, expected):
        return CheckpointVerification(
            False,
            "none",
            f"checksum mismatch in {p.name}: expected {expected}, got {actual}",
        )

    return CheckpointVerification(True, f"sha256:{actual}", "verified", data)


def audit_configured_checkpoints() -> dict[str, dict[str, Any]]:
    """Inspect all standard model environment variables and report verification status."""
    vars_list = (
        "VOICEGUARD_SPOOF_MODEL",
        "VOICEGUARD_ECAPA_WEIGHTS",
        "CHAIN_EYE_GNN_WEIGHTS",
    )
    report: dict[str, dict[str, Any]] = {}
    for var in vars_list:
        val = os.getenv(var, "").strip()
        if not val:
            report[var] = {"configured": False, "verified": False, "mode": "heuristic", "reason": "unset"}
        else:
            res = verify_checkpoint(val)
            report[var] = {
                "configured": True,
                "verified": res.ok,
                "mode": "live" if res.ok else "heuristic",
                "model_hash": res.model_hash,
                "reason": res.reason,
            }
    return report

