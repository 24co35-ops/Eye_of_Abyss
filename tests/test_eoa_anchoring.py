"""Unit tests for PR 5: Hardened EVM anchoring, idempotency, nonce safety, gas bump, DLQ retry."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from eoa.anchoring import DeadLetterQueue, HardenedAnchorClient, NonceManager
from eoa.cli import main
from eoa.core.interfaces import compute_canonical_evidence_hash
from eoa.storage import get_storage_backend
from shared.schemas import EvidenceObject


@dataclass
class _FakeSignedTx:
    raw_transaction: bytes = b"\xde\xad\xbe\xef"


class _FakeEthAccount:
    def __init__(self, addr: str = "0x1111111111111111111111111111111111111111"):
        self.address = addr

    def from_key(self, _pk: str):
        return self

    def sign_transaction(self, tx_dict: dict[str, Any], private_key: str) -> _FakeSignedTx:
        return _FakeSignedTx(raw_transaction=json.dumps(tx_dict, sort_keys=True).encode("utf-8"))


class _FakeTxFunction:
    def __init__(self, recorder: list[dict[str, Any]]):
        self._recorder = recorder

    def estimate_gas(self, _tx: dict[str, Any]) -> int:
        return 120_000

    def build_transaction(self, params: dict[str, Any]) -> dict[str, Any]:
        self._recorder.append(dict(params))
        return params


class _FakeContract:
    def __init__(self, recorder: list[dict[str, Any]]):
        self.functions = self
        self._recorder = recorder

    def anchor(self, *_args: Any) -> _FakeTxFunction:
        return _FakeTxFunction(self._recorder)


class _FakeEth:
    def __init__(
        self,
        fail_attempts: int = 0,
        permanent_error: str | None = None,
        initial_nonce: int = 7,
    ):
        self.account = _FakeEthAccount()
        self.chain_id = 80002
        self.gas_price = 30_000_000_000
        self.max_priority_fee = 2_000_000_000
        self._initial_nonce = initial_nonce
        self.fail_attempts = fail_attempts
        self.permanent_error = permanent_error
        self.built_txs: list[dict[str, Any]] = []
        self.sent_count = 0

    def get_transaction_count(self, _addr: str, _block: str = "pending") -> int:
        return self._initial_nonce

    def get_block(self, _tag: str) -> dict[str, Any]:
        return {"baseFeePerGas": 15_000_000_000}

    def contract(self, address: str, abi: Any) -> _FakeContract:
        return _FakeContract(self.built_txs)

    def send_raw_transaction(self, _raw: bytes) -> bytes:
        self.sent_count += 1
        if self.permanent_error:
            raise RuntimeError(self.permanent_error)
        if self.sent_count <= self.fail_attempts:
            raise ConnectionError(f"Transient RPC timeout on send #{self.sent_count}")
        return bytes.fromhex(f"{self.sent_count:064x}")

    def wait_for_transaction_receipt(self, tx_hash_bytes: bytes, timeout: int = 120) -> dict[str, Any]:
        return {"status": 1, "transactionHash": tx_hash_bytes}


class _FakeWeb3:
    def __init__(self, fail_attempts: int = 0, permanent_error: str | None = None, initial_nonce: int = 7):
        self.eth = _FakeEth(fail_attempts=fail_attempts, permanent_error=permanent_error, initial_nonce=initial_nonce)

    def is_connected(self) -> bool:
        return True


@pytest.fixture
def isolated_anchor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("EOA_HOME", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("EOA_DATABASE_URL", raising=False)
    monkeypatch.delenv("PINATA_JWT", raising=False)
    monkeypatch.delenv("PINATA_API_KEY", raising=False)
    monkeypatch.delenv("PINATA_SECRET_KEY", raising=False)
    return tmp_path


def _make_evidence(case_id, idx: int = 1) -> EvidenceObject:
    from shared.provenance import Provenance

    ev = EvidenceObject(
        case_id=case_id,
        module_id="shadowtrace",
        verdict=f"Verdict #{idx}",
        verdict_code="ATTRIBUTED",
        confidence=0.9,
        confidence_tier="high",
        payload={"idx": idx},
        provenance=Provenance(
            mode="heuristic",
            provider="shadowtrace.stylometry",
            model_id="stylometry-knn-v1",
            model_hash="none",
        ),
        ipfs_cid="bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",
    )
    ev.hash_sha256 = compute_canonical_evidence_hash(ev.model_dump(mode="json"))
    return ev


@pytest.mark.asyncio
async def test_anchor_idempotency_never_double_spends(isolated_anchor_env: Path):
    """Retrying an already-confirmed anchor returns cached result with zero extra RPC calls."""
    fake_w3 = _FakeWeb3(initial_nonce=10)
    backend = get_storage_backend()
    try:
        ev = _make_evidence(uuid4(), idx=1)
        stored, _ = await backend.submit_evidence(ev, mode="anchored")

        client = HardenedAnchorClient(
            backend=backend,
            rpc_url="https://rpc.example",
            private_key="0x" + "11" * 32,
            contract_address="0x89F2A93C72E34159042b781E6B8c4D1194209581",
            base_backoff_sec=0.0,
            w3_factory=lambda _rpc: fake_w3,
        )

        first = await client.anchor_evidence(stored.model_dump(mode="json"))
        second = await client.anchor_evidence(stored.model_dump(mode="json"))

        assert first.status == "CONFIRMED"
        assert first.deduplicated is False
        assert second.status == "CONFIRMED"
        assert second.deduplicated is True
        assert second.tx_hash == first.tx_hash
        assert fake_w3.eth.sent_count == 1
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_concurrent_anchors_allocate_monotonic_nonces(isolated_anchor_env: Path):
    """Verify NonceManager assigns distinct strictly increasing nonces sequentially."""
    fake_w3 = _FakeWeb3(initial_nonce=42)
    backend = get_storage_backend()
    try:
        cid = uuid4()
        evs = [_make_evidence(cid, idx=i) for i in range(3)]
        for ev in evs:
            await backend.submit_evidence(ev, mode="anchored")

        client = HardenedAnchorClient(
            backend=backend,
            rpc_url="https://rpc.example",
            private_key="0x" + "22" * 32,
            contract_address="0x89F2A93C72E34159042b781E6B8c4D1194209581",
            base_backoff_sec=0.0,
            w3_factory=lambda _rpc: fake_w3,
        )

        outcomes = await asyncio.gather(
            *[client.anchor_evidence(e.model_dump(mode="json")) for e in evs]
        )
        nonces = [o.nonce for o in outcomes]
        assert nonces == [42, 43, 44]
        assert all(o.status == "CONFIRMED" for o in outcomes)
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_gas_fee_escalation_on_transient_retries(isolated_anchor_env: Path):
    """Verify failed attempts escalate EIP-1559 maxFeePerGas and maxPriorityFeePerGas by 1.15x."""
    fake_w3 = _FakeWeb3(fail_attempts=2, initial_nonce=5)
    backend = get_storage_backend()
    try:
        ev = _make_evidence(uuid4(), idx=9)
        await backend.submit_evidence(ev, mode="anchored")

        client = HardenedAnchorClient(
            backend=backend,
            rpc_url="https://rpc.example",
            private_key="0x" + "33" * 32,
            contract_address="0x89F2A93C72E34159042b781E6B8c4D1194209581",
            max_retries=3,
            base_backoff_sec=0.0,
            gas_bump_factor=1.15,
            w3_factory=lambda _rpc: fake_w3,
        )

        outcome = await client.anchor_evidence(ev.model_dump(mode="json"))
        assert outcome.status == "CONFIRMED"
        assert outcome.attempts == 3
        assert len(fake_w3.eth.built_txs) == 3

        fees = [tx["maxFeePerGas"] for tx in fake_w3.eth.built_txs]
        prios = [tx["maxPriorityFeePerGas"] for tx in fake_w3.eth.built_txs]
        assert fees[0] < fees[1] < fees[2]
        assert prios[0] < prios[1] < prios[2]
        assert all(tx["nonce"] == 5 for tx in fake_w3.eth.built_txs)
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_dead_letter_file_and_retry_recovery(isolated_anchor_env: Path):
    """Failed anchor lands in dead_letter.jsonl; subsequent retry confirms and removes it."""
    failing_w3 = _FakeWeb3(permanent_error="RPC 503 service unavailable", initial_nonce=1)
    backend = get_storage_backend()
    try:
        ev = _make_evidence(uuid4(), idx=77)
        await backend.submit_evidence(ev, mode="anchored")

        failing_client = HardenedAnchorClient(
            backend=backend,
            rpc_url="https://rpc.example",
            private_key="0x" + "44" * 32,
            contract_address="0x89F2A93C72E34159042b781E6B8c4D1194209581",
            max_retries=2,
            base_backoff_sec=0.0,
            w3_factory=lambda _rpc: failing_w3,
        )

        failed_outcome = await failing_client.anchor_evidence(ev.model_dump(mode="json"))
        assert failed_outcome.status == "DEAD_LETTER"
        assert backend.config.dead_letter_path.exists()

        dlq_entries = DeadLetterQueue(backend.config.dead_letter_path).list_entries()
        assert len(dlq_entries) == 1
        assert dlq_entries[0].idempotency_key == failed_outcome.idempotency_key

        # Now RPC recovers: retry via retry_dead_letters
        healthy_w3 = _FakeWeb3(initial_nonce=1)
        recovery_client = HardenedAnchorClient(
            backend=backend,
            rpc_url="https://rpc.example",
            private_key="0x" + "44" * 32,
            contract_address="0x89F2A93C72E34159042b781E6B8c4D1194209581",
            base_backoff_sec=0.0,
            w3_factory=lambda _rpc: healthy_w3,
        )
        retried = await recovery_client.retry_dead_letters(retry_all=True)
        assert len(retried) == 1
        assert retried[0].status == "CONFIRMED"
        assert retried[0].tx_hash is not None

        # Dead-letter entry is removed and case evidence updated
        assert DeadLetterQueue(backend.config.dead_letter_path).list_entries() == []
        stored_case = await backend.get_case(ev.case_id)
        assert stored_case is not None
        assert stored_case.status == "ANCHORED"
        assert stored_case.evidence[0].chain_anchor == retried[0].tx_hash
    finally:
        await backend.close()


def test_cli_anchor_retry_empty_queue(isolated_anchor_env: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("POLYGON_RPC_URL", "https://rpc.example")
    monkeypatch.setenv("PRIVATE_KEY", "0x" + "55" * 32)
    monkeypatch.setenv("EVIDENCE_REGISTRY_ADDRESS", "0x89F2A93C72E34159042b781E6B8c4D1194209581")

    rc = main(["anchor", "retry", "--all", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["retried"] == []

