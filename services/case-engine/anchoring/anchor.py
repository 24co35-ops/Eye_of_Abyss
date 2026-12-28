"""
Blockchain and IPFS anchoring module for Eye of Abyss.
Implements the full Evidence Registry flow from design-doc.md §4:
  1. Pin canonical evidence JSON to IPFS (via Pinata REST API) -> returns CID.
  2. Compute canonical SHA-256 hash of evidence object -> returns 0x... and bytes32.
  3. Submit hash + case_id + module_id + CID to EvidenceRegistry smart contract on Polygon -> returns tx_hash.
  4. Query on-chain verification status.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx

from shared.abi import EVIDENCE_REGISTRY_ABI
from shared.canonical import canonical_sha256_digest

try:
    from web3 import Web3
    from web3.exceptions import ContractLogicError, TransactionNotFound
except ImportError:
    class ContractLogicError(Exception):  # type: ignore
        pass

    class TransactionNotFound(Exception):  # type: ignore
        pass

    class Web3:  # type: ignore
        @staticmethod
        def to_checksum_address(addr: str) -> str:
            return addr

        class HTTPProvider:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

logger = logging.getLogger("case_engine.anchoring")


class AnchorUnavailable(RuntimeError):
    """Raised when RPC, signer key, or EvidenceRegistry contract is unavailable."""


class IPFSUnavailable(RuntimeError):
    """Raised when Pinata IPFS credentials or API are unavailable."""


PINATA_PIN_JSON_URL = "https://api.pinata.cloud/pinning/pinJSONToIPFS"


def compute_evidence_hash(data: Any) -> tuple[str, bytes]:
    """Compute deterministic canonical SHA-256 hash of an evidence object."""
    return canonical_sha256_digest(data)


async def pin_to_pinata(
    evidence_dict: dict,
    name: str | None = None,
    jwt_token: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Pin canonical evidence JSON to IPFS via Pinata REST API and return CID."""
    jwt = jwt_token or os.getenv("PINATA_JWT", "").strip()
    key = api_key or os.getenv("PINATA_API_KEY", "").strip()
    sec = secret_key or os.getenv("PINATA_SECRET_KEY", "").strip()

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if jwt:
        headers["Authorization"] = f"Bearer {jwt}"
    elif key and sec:
        headers["pinata_api_key"] = key
        headers["pinata_secret_api_key"] = sec
    else:
        raise IPFSUnavailable("Pinata credentials not configured (set PINATA_JWT or PINATA_API_KEY/PINATA_SECRET_KEY)")

    ev_id = str(evidence_dict.get("evidence_id", "unknown"))
    case_id = str(evidence_dict.get("case_id", ""))
    module_id = str(evidence_dict.get("module_id", ""))

    payload = {
        "pinataContent": evidence_dict,
        "pinataMetadata": {
            "name": name or f"evidence-{ev_id}",
            "keyvalues": {
                "case_id": case_id,
                "module_id": module_id,
            },
        },
        "pinataOptions": {
            "cidVersion": 1,
        },
    }

    client = http_client or httpx.AsyncClient(timeout=30.0)
    try:
        try:
            response = await client.post(PINATA_PIN_JSON_URL, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise IPFSUnavailable(f"Pinata request failed: {exc}") from exc
        if response.status_code not in (200, 201):
            raise IPFSUnavailable(
                f"Pinata IPFS pinning failed with HTTP {response.status_code}: {response.text}"
            )
        data = response.json()
        cid = data.get("IpfsHash")
        if not cid:
            raise IPFSUnavailable(f"Pinata response missing 'IpfsHash': {data}")
        return cid
    finally:
        if http_client is None:
            await client.aclose()


def anchor_evidence_onchain(
    evidence_hash_hex: str,
    case_id: str,
    module_id: str,
    ipfs_cid: str,
    rpc_url: str | None = None,
    private_key: str | None = None,
    contract_address: str | None = None,
    w3_instance: Web3 | None = None,
) -> str:
    """Submit evidence hash, case_id, module_id, and ipfs_cid to EvidenceRegistry."""
    rpc = rpc_url if rpc_url is not None else os.getenv("POLYGON_RPC_URL", "").strip()
    pk = private_key if private_key is not None else os.getenv("PRIVATE_KEY", "").strip()
    addr = contract_address if contract_address is not None else os.getenv("EVIDENCE_REGISTRY_ADDRESS", "").strip()

    if not pk or not addr or (not rpc and w3_instance is None):
        raise AnchorUnavailable(
            "Blockchain anchoring requires POLYGON_RPC_URL, PRIVATE_KEY, and EVIDENCE_REGISTRY_ADDRESS"
        )

    w3 = w3_instance or Web3(Web3.HTTPProvider(rpc))
    if not w3.is_connected():
        raise AnchorUnavailable(f"Could not connect to Polygon RPC endpoint: {rpc}")

    account = w3.eth.account.from_key(pk)
    checksum_contract_addr = Web3.to_checksum_address(addr)
    contract = w3.eth.contract(address=checksum_contract_addr, abi=EVIDENCE_REGISTRY_ABI)

    # Normalize hash to 32 bytes
    clean_hex = evidence_hash_hex.removeprefix("0x")
    if len(clean_hex) != 64:
        raise ValueError(f"Invalid SHA-256 hash length: {evidence_hash_hex}")
    bytes32_hash = bytes.fromhex(clean_hex)

    # Prepare transaction parameters
    nonce = w3.eth.get_transaction_count(account.address, "pending")
    chain_id = w3.eth.chain_id
    gas_price = w3.eth.gas_price

    tx_function = contract.functions.anchor(
        bytes32_hash,
        str(case_id),
        str(module_id),
        str(ipfs_cid),
    )

    try:
        estimated_gas = tx_function.estimate_gas({"from": account.address})
        gas_limit = int(estimated_gas * 1.25)
    except Exception:
        gas_limit = 250_000

    tx_data = tx_function.build_transaction({
        "from": account.address,
        "nonce": nonce,
        "gas": gas_limit,
        "gasPrice": gas_price,
        "chainId": chain_id,
    })

    signed_tx = w3.eth.account.sign_transaction(tx_data, private_key=pk)
    raw_tx = getattr(signed_tx, "raw_transaction", None) or signed_tx.rawTransaction
    tx_hash_bytes = w3.eth.send_raw_transaction(raw_tx)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=120)

    raw_tx_hash = receipt.get("transactionHash")
    if hasattr(raw_tx_hash, "to_0x_hex"):
        tx_hash_hex = raw_tx_hash.to_0x_hex()
    elif hasattr(raw_tx_hash, "hex"):
        h = raw_tx_hash.hex()
        tx_hash_hex = h if h.startswith("0x") else "0x" + h
    elif isinstance(raw_tx_hash, str):
        tx_hash_hex = raw_tx_hash if raw_tx_hash.startswith("0x") else "0x" + raw_tx_hash
    else:
        tx_hash_hex = str(raw_tx_hash)

    if receipt.get("status") != 1:
        raise RuntimeError(f"On-chain anchoring transaction reverted! Tx: {tx_hash_hex}")

    return tx_hash_hex


def verify_evidence_onchain(
    evidence_hash_hex: str,
    rpc_url: str | None = None,
    contract_address: str | None = None,
    w3_instance: Web3 | None = None,
) -> dict[str, Any]:
    """Verify if evidence hash is anchored in the EvidenceRegistry contract."""
    rpc = rpc_url if rpc_url is not None else os.getenv("POLYGON_RPC_URL", "").strip()
    addr = contract_address if contract_address is not None else os.getenv("EVIDENCE_REGISTRY_ADDRESS", "").strip()

    if not addr or (not rpc and w3_instance is None):
        return {
            "is_anchored": False,
            "verified": False,
            "timestamp": 0,
            "datetime": None,
            "note": "Contract address or RPC URL not configured",
        }

    w3 = w3_instance or Web3(Web3.HTTPProvider(rpc))
    if not w3.is_connected():
        raise AnchorUnavailable(f"Could not connect to Polygon RPC endpoint: {rpc}")

    checksum_contract_addr = Web3.to_checksum_address(addr)
    contract = w3.eth.contract(address=checksum_contract_addr, abi=EVIDENCE_REGISTRY_ABI)

    clean_hex = evidence_hash_hex.removeprefix("0x")
    bytes32_hash = bytes.fromhex(clean_hex)

    is_anchored, ts = contract.functions.verify(bytes32_hash).call()
    verified = bool(is_anchored and ts > 0)
    dt = datetime.fromtimestamp(ts, tz=UTC).isoformat() if ts > 0 else None

    return {
        "is_anchored": bool(is_anchored),
        "verified": verified,
        "timestamp": ts,
        "datetime": dt,
        "evidence_hash": evidence_hash_hex,
    }


async def anchor_evidence(
    evidence_data: Any,
    db_session: Any | None = None,
    rpc_url: str | None = None,
    private_key: str | None = None,
    contract_address: str | None = None,
    jwt_token: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    w3_instance: Web3 | None = None,
) -> dict[str, Any]:
    """
    Executes the complete end-to-end evidence anchoring flow:
      1. Pins canonical JSON to IPFS (via Pinata) -> CID
      2. Computes SHA-256 hash -> hex hash & bytes32
      3. Calls EvidenceRegistry.anchor() on Polygon -> tx_hash
      4. Optionally updates Database Evidence record
      5. Returns result dictionary.
    """
    # 1. Prepare dictionary representation
    if hasattr(evidence_data, "model_dump"):
        ev_dict = evidence_data.model_dump(mode="json")
    elif hasattr(evidence_data, "dict"):
        ev_dict = evidence_data.dict()
    elif isinstance(evidence_data, dict):
        ev_dict = dict(evidence_data)
    else:
        raise TypeError(f"Unsupported evidence_data type: {type(evidence_data).__name__}")

    case_id = str(ev_dict.get("case_id", ""))
    module_id = str(ev_dict.get("module_id", ""))
    evidence_id = str(ev_dict.get("evidence_id", ""))

    # 2. Pin to IPFS via Pinata
    ipfs_cid = await pin_to_pinata(
        ev_dict,
        name=f"evidence-{evidence_id}",
        jwt_token=jwt_token,
        http_client=http_client,
    )

    # 3. Compute deterministic canonical SHA-256 hash
    ev_hash_hex, _ = compute_evidence_hash(ev_dict)

    # 4. Anchor on Polygon
    tx_hash = anchor_evidence_onchain(
        evidence_hash_hex=ev_hash_hex,
        case_id=case_id,
        module_id=module_id,
        ipfs_cid=ipfs_cid,
        rpc_url=rpc_url,
        private_key=private_key,
        contract_address=contract_address,
        w3_instance=w3_instance,
    )

    # 5. Update DB if session provided
    if db_session is not None:
        try:
            from sqlalchemy import select

            from services.case_engine.db import Evidence

            uid = UUID(evidence_id) if isinstance(evidence_id, str) else evidence_id
            stmt = select(Evidence).where(Evidence.evidence_id == uid)
            row = (await db_session.execute(stmt)).scalar_one_or_none()
            if row:
                row.chain_anchor = tx_hash
                row.ipfs_cid = ipfs_cid
                row.hash_sha256 = ev_hash_hex
                await db_session.commit()
        except Exception as e:
            logger.error(f"Failed to update database evidence record {evidence_id}: {e}")

    return {
        "evidence_id": evidence_id,
        "case_id": case_id,
        "module_id": module_id,
        "hash_sha256": ev_hash_hex,
        "ipfs_cid": ipfs_cid,
        "tx_hash": tx_hash,
    }
