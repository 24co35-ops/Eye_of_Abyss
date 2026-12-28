"""I1: Anchoring honesty — no simulated hashes ever reach anchored state or DB."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest


def test_anchoring_unavailable_raises_instead_of_mock():
    """I1: Unconfigured RPC/contract/Pinata must raise typed unavailability, never mock hashes."""
    from services.case_engine.anchoring.anchor import (
        AnchorUnavailable,
        IPFSUnavailable,
        anchor_evidence_onchain,
        pin_to_pinata,
    )
    import asyncio

    with patch.dict(
        os.environ,
        {"PINATA_JWT": "", "PINATA_API_KEY": "", "PINATA_SECRET_KEY": ""},
    ):
        with pytest.raises(IPFSUnavailable):
            asyncio.run(pin_to_pinata({"case_id": "c1", "module_id": "vg"}))

    with patch.dict(
        os.environ,
        {"PRIVATE_KEY": "", "EVIDENCE_REGISTRY_ADDRESS": "", "POLYGON_RPC_URL": ""},
    ):
        with pytest.raises(AnchorUnavailable):
            anchor_evidence_onchain(
                evidence_hash_hex="0x" + "ab" * 32,
                case_id=str(uuid4()),
                module_id="voiceguard",
                ipfs_cid="bafyrealcid123456",
            )


def test_web3_adapter_missing_creds_never_succeeds():
    """I1: Web3BlockchainAdapter without RPC/key/contract must fail closed (success=False)."""
    from shared.blockchain_adapters import Web3BlockchainAdapter

    adapter = Web3BlockchainAdapter(
        network_name="polygon",
        rpc_url="",
        private_key="",
        contract_address="",
        explorer_base_url="https://amoy.polygonscan.com",
    )
    res = adapter.anchor_hash("0x" + "11" * 32, str(uuid4()), "voiceguard", "bafy123")
    assert res.success is False
    assert not res.tx_hash


def test_verify_requires_reachable_rpc_and_registry_confirmation():
    """I1: A result is verified only if a reachable RPC and EvidenceRegistry.verify() confirm it."""
    from services.case_engine.anchoring.anchor import AnchorUnavailable, verify_evidence_onchain

    with patch.dict(os.environ, {"EVIDENCE_REGISTRY_ADDRESS": "", "POLYGON_RPC_URL": ""}):
        res = verify_evidence_onchain("0x" + "cc" * 32)
        assert res["is_anchored"] is False
        assert res.get("verified", False) is False

    # Unreachable RPC must fail closed or return unverified
    mock_w3 = MagicMock()
    mock_w3.is_connected.return_value = False
    with pytest.raises((AnchorUnavailable, ConnectionError)):
        verify_evidence_onchain(
            "0x" + "cc" * 32,
            rpc_url="http://127.0.0.1:1",
            contract_address="0x1234567890123456789012345678901234567890",
            w3_instance=mock_w3,
        )

    # Reachable RPC returning False -> verified must be False
    mock_w3.is_connected.return_value = True
    mock_contract = MagicMock()
    mock_contract.functions.verify.return_value.call.return_value = (False, 0)
    mock_w3.eth.contract.return_value = mock_contract
    res_false = verify_evidence_onchain(
        "0x" + "cc" * 32,
        contract_address="0x1234567890123456789012345678901234567890",
        w3_instance=mock_w3,
    )
    assert res_false["is_anchored"] is False
    assert res_false["verified"] is False


def test_stub_module_removed():
    """I1: anchoring/stub.py must not exist."""
    import pathlib

    stub_path = pathlib.Path(__file__).resolve().parents[2] / "services" / "case-engine" / "anchoring" / "stub.py"
    assert not stub_path.exists(), "anchoring/stub.py must be deleted"

