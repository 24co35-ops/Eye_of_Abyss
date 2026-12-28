"""Case bundle export, import, and cryptographic verification wrappers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eob.core.canonical import canonical_sha256
from eob.core.config import EOBConfig
from eob.core.errors import IntegrityError, NotFoundError
from eob.core.store import LocalCaseStore


def export_bundle(store: LocalCaseStore, case_id: str, output_path: Path) -> Path:
    from shared.case_transfer import export_case_package

    case = store.get_case(case_id)
    ev_list = list(case.get("evidence", []))
    case_meta = {k: v for k, v in case.items() if k != "evidence"}
    zip_bytes = export_case_package(case_meta, ev_list)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(zip_bytes)
    return out


def verify_bundle(bundle_path: Path) -> dict[str, Any]:
    from shared.case_transfer import import_case_package

    p = Path(bundle_path)
    if not p.is_file():
        raise NotFoundError(f"Bundle file not found: {p}")

    try:
        case_dict, evidence_list, artifacts = import_case_package(p.read_bytes())
    except ValueError as exc:
        raise IntegrityError(str(exc)) from exc

    verified_evidence: list[dict[str, Any]] = []
    for ev in evidence_list:
        expected = canonical_sha256(ev)
        if ev.get("hash_sha256") != expected:
            raise IntegrityError(
                f"Evidence {ev.get('evidence_id')} canonical hash mismatch: "
                f"{ev.get('hash_sha256')} != {expected}"
            )
        verified_evidence.append(
            {
                "evidence_id": ev.get("evidence_id"),
                "module_id": ev.get("module_id"),
                "hash_sha256": expected,
                "provenance_mode": (ev.get("provenance") or {}).get("mode", "unknown"),
            }
        )

    return {
        "bundle": str(p),
        "case_id": case_dict.get("case_id"),
        "evidence_count": len(verified_evidence),
        "artifact_count": len(artifacts),
        "verified": True,
        "evidence": verified_evidence,
    }


def import_bundle(store: LocalCaseStore, bundle_path: Path, config: EOBConfig) -> dict[str, Any]:
    from shared.case_transfer import import_case_package

    # Verify checksums + canonical hashes before touching DB
    verify_bundle(bundle_path)
    case_dict, evidence_list, _ = import_case_package(Path(bundle_path).read_bytes())

    cid = str(case_dict["case_id"])
    store.create_case(
        case_id=cid,
        complainant_type=case_dict.get("complainant_type", "imported_bundle"),
        reported_loss=case_dict.get("reported_loss"),
        modules_assigned=case_dict.get("modules_assigned") or [],
        created_by=config.officer_id,
        status="CREATED",
    )
    for ev in evidence_list:
        # Import as unverified draft: strip chain_anchor claims
        sanitized = {**ev, "chain_anchor": None}
        store.add_evidence(cid, sanitized)

    return store.update_case(
        cid,
        status="CREATED",
        convergence=case_dict.get("convergence"),
        anchor_tx_hashes=[],
        audit_entry={
            "ts": datetime.now(UTC).isoformat(),
            "actor": config.officer_id,
            "action": "IMPORTED_BUNDLE_DRAFT",
        },
    )

