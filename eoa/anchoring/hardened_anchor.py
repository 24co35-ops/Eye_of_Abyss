"""Hardened blockchain anchoring engine for Eye of Abyss.

Provides:
- Idempotency key deduplication backed by EOAAnchorRecord so retries never double-anchor.
- Thread-safe sequential NonceManager preventing nonce collisions across concurrent tasks.
- EIP-1559 dynamic gas estimation with exponential backoff and fee bumping (1.15x per retry).
- Dead-letter JSONL persistence (~/.eob/dead_letter.jsonl) replayable via `eoa anchor retry`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from uuid import UUID

import httpx
from sqlalchemy import select

from eoa.core.logging import bind_case_id, get_case_logger
from eoa.storage.backend import SQLStorageBackend
from eoa.storage.models import EOAAnchorRecord, utc_now

logger = get_case_logger("eoa.anchoring")

PINATA_PIN_JSON_URL = "https://api.pinata.cloud/pinning/pinJSONToIPFS"

EVIDENCE_REGISTRY_ABI = [
    {
        "inputs": [
            {"internalType": "bytes32", "name": "evidenceHash", "type": "bytes32"},
            {"internalType": "string", "name": "caseId", "type": "string"},
            {"internalType": "string", "name": "moduleId", "type": "string"},
            {"internalType": "string", "name": "ipfsCid", "type": "string"},
        ],
        "name": "anchor",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "bytes32", "name": "evidenceHash", "type": "bytes32"}],
        "name": "verify",
        "outputs": [
            {"internalType": "bool", "name": "isAnchored", "type": "bool"},
            {"internalType": "uint256", "name": "timestamp", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
]

_NON_RETRYABLE_PATTERNS = (
    "already anchored",
    "caller not authorized",
    "caller is not the owner",
    "contract is paused",
    "insufficient funds",
)


def compute_anchor_idempotency_key(
    evidence_hash: str,
    network: str,
    contract_address: str,
) -> str:
    """Deterministic key tying an evidence hash to a specific network & registry contract."""
    raw = f"{evidence_hash.lower()}:{network.lower()}:{contract_address.lower()}".encode("utf-8")
    return "anch_" + hashlib.sha256(raw).hexdigest()[:40]


@dataclass
class AnchorOutcome:
    """Structured result of an anchoring operation."""

    idempotency_key: str
    evidence_id: str
    case_id: str
    module_id: str
    evidence_hash: str
    network: str
    status: str  # CONFIRMED | DEAD_LETTER | FAILED
    tx_hash: Optional[str] = None
    ipfs_cid: Optional[str] = None
    nonce: Optional[int] = None
    attempts: int = 0
    deduplicated: bool = False
    error: Optional[str] = None


@dataclass
class DeadLetterEntry:
    """Serializable failed anchor entry written to ~/.eob/dead_letter.jsonl."""

    idempotency_key: str
    case_id: str
    evidence_id: str
    module_id: str
    evidence_hash: str
    network: str
    contract_address: str
    ipfs_cid: Optional[str]
    error: str
    attempts: int
    failed_at: str
    evidence_payload: dict[str, Any]


class DeadLetterQueue:
    """Append-safe JSONL store for failed anchors replayable via `eoa anchor retry`."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, entry: DeadLetterEntry) -> None:
        with self._lock:
            existing = self._read_all_unlocked()
            # Replace existing entry with same idempotency_key so retries don't duplicate DLQ lines
            filtered = [e for e in existing if e.idempotency_key != entry.idempotency_key]
            filtered.append(entry)
            self._write_all_unlocked(filtered)

    def list_entries(self) -> list[DeadLetterEntry]:
        with self._lock:
            return self._read_all_unlocked()

    def remove(self, idempotency_key: str) -> bool:
        with self._lock:
            existing = self._read_all_unlocked()
            kept = [e for e in existing if e.idempotency_key != idempotency_key]
            if len(kept) == len(existing):
                return False
            self._write_all_unlocked(kept)
            return True

    def _read_all_unlocked(self) -> list[DeadLetterEntry]:
        if not self.path.exists():
            return []
        entries: list[DeadLetterEntry] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
                entries.append(DeadLetterEntry(**raw))
            except Exception:
                continue
        return entries

    def _write_all_unlocked(self, entries: list[DeadLetterEntry]) -> None:
        if not entries:
            self.path.write_text("", encoding="utf-8")
            return
        lines = [json.dumps(asdict(e), default=str) for e in entries]
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class NonceManager:
    """Thread-safe sequential nonce allocator per EVM sender address."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_nonces: dict[str, int] = {}

    def acquire(self, w3: Any, address: str) -> int:
        key = address.lower()
        with self._lock:
            chain_pending = int(w3.eth.get_transaction_count(address, "pending"))
            local_next = self._next_nonces.get(key, chain_pending)
            assigned = max(chain_pending, local_next)
            self._next_nonces[key] = assigned + 1
            return assigned

    def reset(self, address: str) -> None:
        with self._lock:
            self._next_nonces.pop(address.lower(), None)


def _compute_tx_fee_params(w3: Any, attempt: int, bump_factor: float = 1.15) -> dict[str, int]:
    """Compute EIP-1559 fee parameters (with legacy fallback) scaled for retry escalation."""
    scale = bump_factor ** attempt
    try:
        latest_block = w3.eth.get_block("latest")
        base_fee = latest_block.get("baseFeePerGas") if isinstance(latest_block, dict) else getattr(latest_block, "baseFeePerGas", None)
    except Exception:
        base_fee = None

    if base_fee is not None:
        try:
            prio = int(getattr(w3.eth, "max_priority_fee", 2_000_000_000))
        except Exception:
            prio = 2_000_000_000
        escalated_prio = max(1, int(prio * scale))
        escalated_max = max(escalated_prio, int((int(base_fee) * 2 + prio) * scale))
        return {
            "maxPriorityFeePerGas": escalated_prio,
            "maxFeePerGas": escalated_max,
        }

    base_gas_price = int(getattr(w3.eth, "gas_price", 20_000_000_000))
    return {"gasPrice": max(1, int(base_gas_price * scale))}


def _extract_tx_hash(raw_tx_hash: Any) -> str:
    if hasattr(raw_tx_hash, "to_0x_hex"):
        return str(raw_tx_hash.to_0x_hex())
    if hasattr(raw_tx_hash, "hex"):
        h = str(raw_tx_hash.hex())
        return h if h.startswith("0x") else "0x" + h
    s = str(raw_tx_hash)
    return s if s.startswith("0x") else "0x" + s


def _is_non_retryable(error_text: str) -> bool:
    lowered = error_text.lower()
    return any(pattern in lowered for pattern in _NON_RETRYABLE_PATTERNS)


class HardenedAnchorClient:
    """Production-hardened IPFS + EVM anchoring orchestrator."""

    def __init__(
        self,
        backend: SQLStorageBackend,
        rpc_url: str,
        private_key: str,
        contract_address: str,
        network: str = "polygon",
        max_retries: int = 3,
        base_backoff_sec: float = 0.5,
        gas_bump_factor: float = 1.15,
        w3_factory: Optional[Callable[[str], Any]] = None,
        nonce_manager: Optional[NonceManager] = None,
    ):
        self.backend = backend
        self.rpc_url = rpc_url
        self.private_key = private_key
        self.contract_address = contract_address
        self.network = network
        self.max_retries = max(1, int(max_retries))
        self.base_backoff_sec = max(0.0, float(base_backoff_sec))
        self.gas_bump_factor = max(1.0, float(gas_bump_factor))
        self._w3_factory = w3_factory
        self.nonce_manager = nonce_manager or NonceManager()
        self.dlq = DeadLetterQueue(backend.config.dead_letter_path)
        self._submit_lock = asyncio.Lock()

    async def _pin_to_ipfs(
        self,
        ev_dict: dict[str, Any],
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> str:
        jwt = os.getenv("PINATA_JWT", "").strip()
        api_key = os.getenv("PINATA_API_KEY", "").strip()
        secret_key = os.getenv("PINATA_SECRET_KEY", "").strip()

        ev_hash = str(ev_dict.get("hash_sha256", "")) or "0x" + hashlib.sha256(
            json.dumps(ev_dict, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

        if not jwt and not (api_key and secret_key):
            logger.warning(
                "Pinata credentials not configured; using deterministic local CID stub",
                extra={"evidence_hash": ev_hash},
            )
            return f"QmStub{ev_hash.removeprefix('0x')[:40]}"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if jwt:
            headers["Authorization"] = f"Bearer {jwt}"
        else:
            headers["pinata_api_key"] = api_key
            headers["pinata_secret_api_key"] = secret_key

        payload = {
            "pinataContent": ev_dict,
            "pinataMetadata": {
                "name": f"evidence-{ev_dict.get('evidence_id', 'unknown')}",
                "keyvalues": {
                    "case_id": str(ev_dict.get("case_id", "")),
                    "module_id": str(ev_dict.get("module_id", "")),
                },
            },
            "pinataOptions": {"cidVersion": 1},
        }

        client = http_client or httpx.AsyncClient(timeout=30.0)
        try:
            resp = await client.post(PINATA_PIN_JSON_URL, json=payload, headers=headers)
            if resp.status_code not in (200, 201):
                raise RuntimeError(f"Pinata HTTP {resp.status_code}: {resp.text}")
            cid = resp.json().get("IpfsHash")
            if not cid:
                raise ValueError(f"Pinata response missing IpfsHash: {resp.text}")
            return str(cid)
        finally:
            if http_client is None:
                await client.aclose()

    def _get_web3(self) -> Any:
        if self._w3_factory is not None:
            return self._w3_factory(self.rpc_url)
        from web3 import Web3

        w3 = Web3(Web3.HTTPProvider(self.rpc_url))
        if not w3.is_connected():
            raise ConnectionError(f"Could not connect to RPC endpoint: {self.rpc_url}")
        return w3

    def _send_tx_with_retries(
        self,
        evidence_hash: str,
        case_id: str,
        module_id: str,
        ipfs_cid: str,
    ) -> tuple[str, int, int]:
        """Execute nonce-safe EVM submission with EIP-1559 fee escalation + exponential backoff.

        Returns `(tx_hash, nonce, attempts_used)`.
        """
        from web3 import Web3

        w3 = self._get_web3()
        account = w3.eth.account.from_key(self.private_key)
        checksum_addr = Web3.to_checksum_address(self.contract_address)
        contract = w3.eth.contract(address=checksum_addr, abi=EVIDENCE_REGISTRY_ABI)

        clean_hex = evidence_hash.removeprefix("0x")
        if len(clean_hex) != 64:
            raise ValueError(f"Invalid SHA-256 hash for bytes32 conversion: {evidence_hash}")
        bytes32_hash = bytes.fromhex(clean_hex)

        nonce = self.nonce_manager.acquire(w3, account.address)
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                fee_params = _compute_tx_fee_params(w3, attempt, self.gas_bump_factor)
                tx_fn = contract.functions.anchor(
                    bytes32_hash,
                    str(case_id),
                    str(module_id),
                    str(ipfs_cid),
                )
                try:
                    est = int(tx_fn.estimate_gas({"from": account.address}))
                    gas_limit = int(est * 1.25)
                except Exception:
                    gas_limit = 250_000

                tx_dict: dict[str, Any] = {
                    "from": account.address,
                    "nonce": nonce,
                    "gas": gas_limit,
                    "chainId": int(w3.eth.chain_id),
                    **fee_params,
                }
                built = tx_fn.build_transaction(tx_dict)
                signed = w3.eth.account.sign_transaction(built, private_key=self.private_key)
                raw_tx = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
                tx_hash_bytes = w3.eth.send_raw_transaction(raw_tx)
                receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=120)

                status = receipt.get("status") if isinstance(receipt, dict) else getattr(receipt, "status", 0)
                raw_hash = receipt.get("transactionHash") if isinstance(receipt, dict) else getattr(receipt, "transactionHash", tx_hash_bytes)
                tx_hash_hex = _extract_tx_hash(raw_hash)
                if status != 1:
                    raise RuntimeError(f"EVM transaction reverted (status={status}, tx={tx_hash_hex})")

                return tx_hash_hex, nonce, attempt + 1

            except Exception as exc:
                last_exc = exc
                err_msg = str(exc)
                if "nonce too low" in err_msg.lower() or "already known" in err_msg.lower():
                    self.nonce_manager.reset(account.address)
                    nonce = self.nonce_manager.acquire(w3, account.address)

                if _is_non_retryable(err_msg) or attempt >= self.max_retries - 1:
                    raise RuntimeError(
                        f"EVM anchor failed after {attempt + 1} attempt(s) [nonce={nonce}]: {err_msg}"
                    ) from exc

                delay = self.base_backoff_sec * (2 ** attempt)
                logger.warning(
                    "EVM anchor attempt failed, retrying with escalated gas",
                    extra={
                        "case_id": case_id,
                        "module_id": module_id,
                        "attempt": attempt + 1,
                        "nonce": nonce,
                        "backoff_sec": delay,
                        "error": err_msg,
                    },
                )
                if delay > 0:
                    time.sleep(delay)

        raise RuntimeError(f"EVM anchor failed: {last_exc}")

    async def anchor_evidence(
        self,
        evidence_data: dict[str, Any],
        idempotency_key: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> AnchorOutcome:
        """Pin to IPFS + submit on-chain transaction with full idempotency and DLQ protection."""
        await self.backend.init()

        case_id = str(evidence_data.get("case_id", ""))
        evidence_id = str(evidence_data.get("evidence_id", ""))
        module_id = str(evidence_data.get("module_id", ""))
        evidence_hash = str(evidence_data.get("hash_sha256", ""))
        if not evidence_hash:
            raw = json.dumps(evidence_data, sort_keys=True, default=str).encode("utf-8")
            evidence_hash = "0x" + hashlib.sha256(raw).hexdigest()

        idem_key = (
            idempotency_key
            or compute_anchor_idempotency_key(evidence_hash, self.network, self.contract_address)
        )

        with bind_case_id(case_id):
            async with self._submit_lock:
                # 1. Idempotency short-circuit: never double-spend or double-anchor
                async with self.backend.session_factory() as session:
                    existing = (
                        await session.execute(
                            select(EOAAnchorRecord).where(EOAAnchorRecord.idempotency_key == idem_key)
                        )
                    ).scalar_one_or_none()

                    if existing is None:
                        existing = (
                            await session.execute(
                                select(EOAAnchorRecord).where(EOAAnchorRecord.evidence_hash == evidence_hash)
                            )
                        ).scalar_one_or_none()

                    if existing and existing.status == "CONFIRMED" and existing.tx_hash:
                        logger.info(
                            "Skipping duplicate anchor; already confirmed",
                            extra={"idempotency_key": existing.idempotency_key, "tx_hash": existing.tx_hash},
                        )
                        return AnchorOutcome(
                            idempotency_key=existing.idempotency_key,
                            evidence_id=evidence_id,
                            case_id=case_id,
                            module_id=module_id,
                            evidence_hash=evidence_hash,
                            network=self.network,
                            status="CONFIRMED",
                            tx_hash=existing.tx_hash,
                            ipfs_cid=existing.ipfs_cid,
                            nonce=existing.nonce,
                            attempts=existing.attempts,
                            deduplicated=True,
                        )

                # 2. Pin to IPFS (or reuse already pinned CID from partial prior attempt)
                ipfs_cid: Optional[str] = existing.ipfs_cid if existing else evidence_data.get("ipfs_cid")
                if not ipfs_cid:
                    try:
                        ipfs_cid = await self._pin_to_ipfs(evidence_data, http_client=http_client)
                    except Exception as exc:
                        return await self._record_failure(
                            idem_key=idem_key,
                            case_id=case_id,
                            evidence_id=evidence_id,
                            module_id=module_id,
                            evidence_hash=evidence_hash,
                            ipfs_cid=None,
                            attempts=1,
                            error=f"IPFS pin failed: {exc}",
                            evidence_data=evidence_data,
                        )

                # 3. Sequential nonce-safe EVM submission with gas escalation & backoff
                try:
                    tx_hash, nonce, attempts_used = await asyncio.to_thread(
                        self._send_tx_with_retries,
                        evidence_hash,
                        case_id,
                        module_id,
                        ipfs_cid,
                    )
                except Exception as exc:
                    return await self._record_failure(
                        idem_key=idem_key,
                        case_id=case_id,
                        evidence_id=evidence_id,
                        module_id=module_id,
                        evidence_hash=evidence_hash,
                        ipfs_cid=ipfs_cid,
                        attempts=self.max_retries,
                        error=str(exc),
                        evidence_data=evidence_data,
                    )

                # 4. Commit confirmation atomically & clear any prior dead-letter entry
                async with self.backend.session_factory() as session:
                    async with session.begin():
                        rec = (
                            await session.execute(
                                select(EOAAnchorRecord).where(EOAAnchorRecord.idempotency_key == idem_key)
                            )
                        ).scalar_one_or_none()
                        now = utc_now()
                        if rec is None:
                            rec = EOAAnchorRecord(
                                idempotency_key=idem_key,
                                evidence_id=UUID(evidence_id) if evidence_id else None,
                                case_id=UUID(case_id),
                                module_id=module_id,
                                evidence_hash=evidence_hash,
                                network=self.network,
                                ipfs_cid=ipfs_cid,
                                tx_hash=tx_hash,
                                nonce=nonce,
                                status="CONFIRMED",
                                attempts=attempts_used,
                                last_error=None,
                                created_at=now,
                                updated_at=now,
                            )
                            session.add(rec)
                        else:
                            rec.ipfs_cid = ipfs_cid
                            rec.tx_hash = tx_hash
                            rec.nonce = nonce
                            rec.status = "CONFIRMED"
                            rec.attempts = rec.attempts + attempts_used
                            rec.last_error = None
                            rec.updated_at = now

                if evidence_id:
                    await self.backend.update_evidence_anchor(
                        evidence_id,
                        tx_hash=tx_hash,
                        ipfs_cid=ipfs_cid,
                    )
                self.dlq.remove(idem_key)

                logger.info(
                    "Evidence anchored on-chain",
                    extra={
                        "idempotency_key": idem_key,
                        "tx_hash": tx_hash,
                        "nonce": nonce,
                        "ipfs_cid": ipfs_cid,
                    },
                )
                return AnchorOutcome(
                    idempotency_key=idem_key,
                    evidence_id=evidence_id,
                    case_id=case_id,
                    module_id=module_id,
                    evidence_hash=evidence_hash,
                    network=self.network,
                    status="CONFIRMED",
                    tx_hash=tx_hash,
                    ipfs_cid=ipfs_cid,
                    nonce=nonce,
                    attempts=attempts_used,
                    deduplicated=False,
                )

    async def _record_failure(
        self,
        idem_key: str,
        case_id: str,
        evidence_id: str,
        module_id: str,
        evidence_hash: str,
        ipfs_cid: Optional[str],
        attempts: int,
        error: str,
        evidence_data: dict[str, Any],
    ) -> AnchorOutcome:
        now = utc_now()
        async with self.backend.session_factory() as session:
            async with session.begin():
                rec = (
                    await session.execute(
                        select(EOAAnchorRecord).where(EOAAnchorRecord.idempotency_key == idem_key)
                    )
                ).scalar_one_or_none()
                if rec is None:
                    rec = EOAAnchorRecord(
                        idempotency_key=idem_key,
                        evidence_id=UUID(evidence_id) if evidence_id else None,
                        case_id=UUID(case_id),
                        module_id=module_id,
                        evidence_hash=evidence_hash,
                        network=self.network,
                        ipfs_cid=ipfs_cid,
                        tx_hash=None,
                        nonce=None,
                        status="DEAD_LETTER",
                        attempts=attempts,
                        last_error=error,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(rec)
                else:
                    rec.ipfs_cid = ipfs_cid or rec.ipfs_cid
                    rec.status = "DEAD_LETTER"
                    rec.attempts = rec.attempts + attempts
                    rec.last_error = error
                    rec.updated_at = now

        dlq_entry = DeadLetterEntry(
            idempotency_key=idem_key,
            case_id=case_id,
            evidence_id=evidence_id,
            module_id=module_id,
            evidence_hash=evidence_hash,
            network=self.network,
            contract_address=self.contract_address,
            ipfs_cid=ipfs_cid,
            error=error,
            attempts=attempts,
            failed_at=now.isoformat(),
            evidence_payload=evidence_data,
        )
        self.dlq.append(dlq_entry)
        logger.error(
            "Anchor failed and moved to dead-letter queue",
            extra={
                "idempotency_key": idem_key,
                "dead_letter_path": str(self.dlq.path),
                "error": error,
            },
        )
        return AnchorOutcome(
            idempotency_key=idem_key,
            evidence_id=evidence_id,
            case_id=case_id,
            module_id=module_id,
            evidence_hash=evidence_hash,
            network=self.network,
            status="DEAD_LETTER",
            ipfs_cid=ipfs_cid,
            attempts=attempts,
            error=error,
        )

    async def retry_dead_letters(
        self,
        target_id: Optional[str] = None,
        retry_all: bool = False,
    ) -> list[AnchorOutcome]:
        """Replay failed anchor transactions persisted in dead_letter.jsonl."""
        entries = self.dlq.list_entries()
        if not entries:
            return []

        if not retry_all:
            if not target_id:
                raise ValueError("Specify either --all or --id <idempotency_key|evidence_id>")
            entries = [
                e for e in entries
                if e.idempotency_key == target_id or e.evidence_id == target_id or e.case_id == target_id
            ]

        outcomes: list[AnchorOutcome] = []
        for entry in entries:
            ev_payload = dict(entry.evidence_payload or {})
            if entry.ipfs_cid and not ev_payload.get("ipfs_cid"):
                ev_payload["ipfs_cid"] = entry.ipfs_cid
            outcome = await self.anchor_evidence(
                ev_payload,
                idempotency_key=entry.idempotency_key,
            )
            outcomes.append(outcome)
        return outcomes

