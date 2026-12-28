"""Pure case lifecycle operations (create, list, converge, approve, anchor, verify, export)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eob.core.canonical import canonical_sha256, canonical_sha256_digest
from eob.core.config import EOBConfig
from eob.core.errors import (
    IntegrityError,
    NotFoundError,
    ProviderUnavailableError,
    UsageError,
)
from eob.core.store import LocalCaseStore


def new_case(
    store: LocalCaseStore,
    config: EOBConfig,
    *,
    complainant_type: str = "cli_investigation",
    reported_loss: str | None = None,
    modules_assigned: list[str] | None = None,
) -> dict[str, Any]:
    return store.create_case(
        complainant_type=complainant_type,
        reported_loss=reported_loss,
        modules_assigned=modules_assigned,
        created_by=config.officer_id,
    )


def list_cases(store: LocalCaseStore) -> list[dict[str, Any]]:
    return store.list_cases()


def show_case(store: LocalCaseStore, case_id: str) -> dict[str, Any]:
    return store.get_case(case_id)


def add_evidence(store: LocalCaseStore, case_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return store.add_evidence(case_id, evidence)


def converge_case(store: LocalCaseStore, case_id: str, config: EOBConfig) -> dict[str, Any]:
    case = store.get_case(case_id)
    ev_list = case.get("evidence", [])
    if len(ev_list) < 2:
        raise UsageError(f"Case {case_id} requires at least 2 evidence items to converge (has {len(ev_list)})")

    from services.case_engine.convergence import compute_signals

    signals = compute_signals(
        [{"module_id": e["module_id"], "payload": e.get("payload") or {}} for e in ev_list]
    )
    return store.update_case(
        case_id,
        status="CONVERGENCE_COMPUTED",
        convergence=signals,
        audit_entry={
            "ts": datetime.now(UTC).isoformat(),
            "actor": config.officer_id,
            "action": "CONVERGENCE_COMPUTED",
        },
    )


def approve_case(store: LocalCaseStore, case_id: str, config: EOBConfig) -> dict[str, Any]:
    case = store.get_case(case_id)
    allowed = {"ACTIVE", "EVIDENCE_SUBMITTED", "CONVERGENCE_COMPUTED"}
    if case["status"] not in allowed:
        raise UsageError(f"Cannot approve case {case_id} from status '{case['status']}'")
    return store.update_case(
        case_id,
        status="READY_TO_ANCHOR",
        audit_entry={
            "ts": datetime.now(UTC).isoformat(),
            "actor": config.officer_id,
            "action": "APPROVED_FOR_ANCHORING",
        },
    )


def anchor_case(store: LocalCaseStore, case_id: str, config: EOBConfig) -> dict[str, Any]:
    """Fail-closed on-chain anchoring via EvidenceRegistry.anchor()."""
    if config.offline:
        raise ProviderUnavailableError("Offline mode enabled; cannot broadcast on-chain anchor transactions.")
    if not (config.chain_rpc_url and config.contract_address and config.private_key):
        raise ProviderUnavailableError(
            "Blockchain anchoring requires POLYGON_RPC_URL, CONTRACT_ADDRESS, and ANCHOR_PRIVATE_KEY."
        )

    case = store.get_case(case_id)
    if case["status"] not in ("READY_TO_ANCHOR", "CONVERGENCE_COMPUTED", "EVIDENCE_SUBMITTED"):
        raise UsageError(f"Cannot anchor from status '{case['status']}'; approve first.")

    unanchored = [e for e in case.get("evidence", []) if not e.get("chain_anchor")]
    if not unanchored:
        raise UsageError(f"No unanchored evidence items found in case {case_id}")

    from web3 import Web3

    from shared.abi import EVIDENCE_REGISTRY_ABI

    w3 = Web3(Web3.HTTPProvider(config.chain_rpc_url, request_kwargs={"timeout": 15}))
    if not w3.is_connected():
        raise ProviderUnavailableError(f"Blockchain RPC unreachable: {config.chain_rpc_url}")

    account = w3.eth.account.from_key(config.private_key)
    contract = w3.eth.contract(
        address=Web3.to_checksum_address(config.contract_address),
        abi=EVIDENCE_REGISTRY_ABI,
    )

    tx_hashes = list(case["anchor_tx_hashes"])
    for ev in unanchored:
        _, digest_bytes = canonical_sha256_digest(ev)
        cid = ev.get("ipfs_cid") or ""
        nonce = w3.eth.get_transaction_count(account.address, "pending")
        tx = contract.functions.anchor(
            digest_bytes,
            str(case_id),
            str(ev.get("module_id") or "cli"),
            cid,
        ).build_transaction(
            {
                "from": account.address,
                "nonce": nonce,
                "gas": 250_000,
                "gasPrice": w3.eth.gas_price,
                "chainId": w3.eth.chain_id,
            }
        )
        signed = account.sign_transaction(tx)
        tx_hash = w3.to_hex(w3.eth.send_raw_transaction(signed.raw_transaction))
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)
        if receipt.get("status", 0) != 1:
            raise ProviderUnavailableError(f"Anchor transaction reverted: {tx_hash}")
        store.mark_evidence_anchored(ev["evidence_id"], tx_hash, cid or None)
        if tx_hash not in tx_hashes:
            tx_hashes.append(tx_hash)

    return store.update_case(
        case_id,
        status="ANCHORED",
        anchor_tx_hashes=tx_hashes,
        audit_entry={
            "ts": datetime.now(UTC).isoformat(),
            "actor": config.officer_id,
            "action": f"ANCHORED ({len(unanchored)} items)",
        },
    )


def verify_case(store: LocalCaseStore, case_id: str, config: EOBConfig) -> dict[str, Any]:
    """Verify canonical evidence hashes locally and confirm any recorded anchors on-chain."""
    case = store.get_case(case_id)
    ev_list = case.get("evidence", [])
    if not ev_list:
        raise NotFoundError(f"No evidence found for case {case_id}")

    results: list[dict[str, Any]] = []
    for ev in ev_list:
        expected = canonical_sha256(ev)
        if ev.get("hash_sha256") != expected:
            raise IntegrityError(
                f"Canonical hash mismatch for evidence {ev['evidence_id']}: {ev.get('hash_sha256')} != {expected}"
            )

        onchain_status: bool | None = None
        if ev.get("chain_anchor"):
            if config.offline or not (config.chain_rpc_url and config.contract_address):
                raise ProviderUnavailableError(
                    "Evidence claims on-chain anchor, but RPC/contract verification is unavailable."
                )
            from web3 import Web3

            from shared.abi import EVIDENCE_REGISTRY_ABI

            w3 = Web3(Web3.HTTPProvider(config.chain_rpc_url, request_kwargs={"timeout": 15}))
            if not w3.is_connected():
                raise ProviderUnavailableError(f"Blockchain RPC unreachable: {config.chain_rpc_url}")
            contract = w3.eth.contract(
                address=Web3.to_checksum_address(config.contract_address),
                abi=EVIDENCE_REGISTRY_ABI,
            )
            _, digest_bytes = canonical_sha256_digest(ev)
            is_anchored, ts = contract.functions.verify(digest_bytes).call()
            if not (is_anchored and ts > 0):
                raise IntegrityError(
                    f"Evidence {ev['evidence_id']} claims anchor {ev['chain_anchor']} not verified on contract."
                )
            onchain_status = True

        results.append(
            {
                "evidence_id": ev["evidence_id"],
                "module_id": ev["module_id"],
                "hash_sha256": expected,
                "canonical_verified": True,
                "onchain_verified": onchain_status,
                "provenance_mode": (ev.get("provenance") or {}).get("mode", "unknown"),
            }
        )

    return {
        "case_id": case_id,
        "status": case["status"],
        "verified": True,
        "evidence_count": len(results),
        "items": results,
    }


def export_case_pdf(store: LocalCaseStore, case_id: str, output_path: Path) -> Path:
    case = store.get_case(case_id)
    from services.case_engine.pdf_export import generate as generate_pdf

    pdf_bytes = generate_pdf(case, case.get("evidence", []), case.get("audit_log", []))
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(pdf_bytes)
    return out

