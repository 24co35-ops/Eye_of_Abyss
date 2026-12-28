"""Staging validation and live end-to-end anchor + verify smoke script.

Checks required Web3/IPFS environment variables, fails closed (exit 4) when missing
or unreachable, and optionally exercises read-only RPC verify() against EvidenceRegistry.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from uuid import uuid4

from eob.core.canonical import canonical_sha256_digest
from shared.abi import EVIDENCE_REGISTRY_ABI

EXIT_OK = 0
EXIT_UNAVAILABLE = 4


def _missing_env() -> list[str]:
    missing: list[str] = []
    if not os.getenv("POLYGON_RPC_URL", "").strip():
        missing.append("POLYGON_RPC_URL")
    addr = (os.getenv("EVIDENCE_REGISTRY_ADDRESS", "").strip() or os.getenv("CONTRACT_ADDRESS", "").strip())
    if not addr:
        missing.append("EVIDENCE_REGISTRY_ADDRESS")
    pk = (os.getenv("ANCHOR_PRIVATE_KEY", "").strip() or os.getenv("PRIVATE_KEY", "").strip())
    if not pk:
        missing.append("PRIVATE_KEY (or ANCHOR_PRIVATE_KEY)")
    has_pinata = bool(
        os.getenv("PINATA_JWT", "").strip()
        or (os.getenv("PINATA_API_KEY", "").strip() and os.getenv("PINATA_SECRET_KEY", "").strip())
    )
    if not has_pinata:
        missing.append("PINATA_JWT (or PINATA_API_KEY + PINATA_SECRET_KEY)")
    return missing


def validate_staging_anchor_env(*, live_rpc: bool = False) -> dict[str, object]:
    missing = _missing_env()
    if missing:
        raise RuntimeError(f"Missing required anchoring credentials: {', '.join(missing)}")

    rpc_url = os.getenv("POLYGON_RPC_URL", "").strip()
    contract_addr = (
        os.getenv("EVIDENCE_REGISTRY_ADDRESS", "").strip()
        or os.getenv("CONTRACT_ADDRESS", "").strip()
    )
    pk = os.getenv("ANCHOR_PRIVATE_KEY", "").strip() or os.getenv("PRIVATE_KEY", "").strip()

    from web3 import Web3

    if not Web3.is_address(contract_addr):
        raise ValueError(f"Invalid EVIDENCE_REGISTRY_ADDRESS format: {contract_addr}")

    sample = {
        "evidence_id": str(uuid4()),
        "case_id": str(uuid4()),
        "module_id": "staging-smoke",
        "verdict": "Smoke canonical check",
    }
    hex_hash, bytes32_hash = canonical_sha256_digest(sample)
    result: dict[str, object] = {
        "status": "validated",
        "rpc_url": rpc_url.split("/v2/")[0],
        "contract_address": Web3.to_checksum_address(contract_addr),
        "private_key_len": len(pk),
        "sample_canonical_hash": hex_hash,
        "live_rpc_checked": False,
    }

    if live_rpc:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 15}))
        if not w3.is_connected():
            raise RuntimeError(f"Blockchain RPC unreachable: {rpc_url}")
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(contract_addr),
            abi=EVIDENCE_REGISTRY_ABI,
        )
        is_anchored, ts = contract.functions.verify(bytes32_hash).call()
        result["chain_id"] = w3.eth.chain_id
        result["zero_probe_verified"] = (is_anchored, ts)
        result["live_rpc_checked"] = True

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate EOB EVM anchoring configuration and staging runbook.")
    parser.add_argument("--live", action="store_true", help="Connect to POLYGON_RPC_URL and run verify() probe")
    args = parser.parse_args(argv)
    try:
        report = validate_staging_anchor_env(live_rpc=args.live)
    except (RuntimeError, ValueError, OSError) as exc:
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "error": str(exc),
                    "runbook": [
                        "1. cd contracts && RELAYER_ADDRESS=0x... npx hardhat run scripts/deploy.ts --network amoy",
                        "2. Set POLYGON_RPC_URL, EVIDENCE_REGISTRY_ADDRESS, PRIVATE_KEY, PINATA_JWT in .env",
                        "3. Re-run python scripts/verify_anchor_e2e.py --live",
                    ],
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_UNAVAILABLE

    print(json.dumps(report, indent=2))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

