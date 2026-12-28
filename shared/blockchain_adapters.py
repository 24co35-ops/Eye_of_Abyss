"""Multi-chain blockchain anchoring adapters for Eye of Abyss.

Supports Polygon, Ethereum, Arbitrum, Base, and Mock adapter for testing.
"""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod

from pydantic import BaseModel

from shared.abi import EVIDENCE_REGISTRY_ABI
from shared.logging_config import setup_logger

logger = setup_logger("eob.blockchain")
_NONCE_LOCK = threading.Lock()
_LOCAL_NONCES: dict[str, int] = {}


class AnchorResult(BaseModel):
    success: bool
    network: str
    tx_hash: str
    block_number: int | None = None
    contract_address: str
    explorer_url: str
    timestamp: str
    error: str | None = None


class BlockchainAdapter(ABC):
    """Abstract base class for blockchain anchoring networks."""

    @abstractmethod
    def get_network_name(self) -> str:
        """Name of the network, e.g. 'polygon', 'ethereum', 'arbitrum'."""

    @abstractmethod
    def anchor_hash(
        self,
        evidence_hash: str,
        case_id: str,
        module_id: str,
        ipfs_cid: str,
    ) -> AnchorResult:
        """Anchor evidence metadata onto the smart contract."""


class Web3BlockchainAdapter(BlockchainAdapter):
    """EVM-compatible blockchain adapter using web3.py."""

    def __init__(
        self,
        network_name: str,
        rpc_url: str,
        private_key: str,
        contract_address: str,
        explorer_base_url: str,
    ):
        self.network_name = network_name
        self.rpc_url = rpc_url
        self.private_key = private_key
        self.contract_address = contract_address
        self.explorer_base_url = explorer_base_url.rstrip("/")

    def get_network_name(self) -> str:
        return self.network_name

    def anchor_hash(
        self,
        evidence_hash: str,
        case_id: str,
        module_id: str,
        ipfs_cid: str,
    ) -> AnchorResult:
        import datetime
        now_iso = datetime.datetime.now(datetime.UTC).isoformat()
        
        if not self.rpc_url or not self.private_key or not self.contract_address:
            logger.warning(f"[{self.network_name}] AnchorUnavailable: missing RPC URL, private key, or contract address")
            return AnchorResult(
                success=False,
                network=self.network_name,
                tx_hash="",
                block_number=None,
                contract_address=self.contract_address,
                explorer_url="",
                timestamp=now_iso,
                error="AnchorUnavailable: rpc_url, private_key, and contract_address are required",
            )

        try:
            from web3 import Web3
            w3 = Web3(Web3.HTTPProvider(self.rpc_url))
            if not w3.is_connected():
                raise ConnectionError(f"Could not connect to RPC at {self.rpc_url}")

            account = w3.eth.account.from_key(self.private_key)
            
            contract = w3.eth.contract(address=Web3.to_checksum_address(self.contract_address), abi=EVIDENCE_REGISTRY_ABI)
            
            # Clean bytes32 hash
            clean_hash = evidence_hash.removeprefix("0x").zfill(64)[:64]
            hash_bytes = bytes.fromhex(clean_hash)

            with _NONCE_LOCK:
                chain_nonce = w3.eth.get_transaction_count(account.address, "pending")
                nonce = max(chain_nonce, _LOCAL_NONCES.get(account.address.lower(), chain_nonce))
                _LOCAL_NONCES[account.address.lower()] = nonce + 1

            tx = contract.functions.anchor(
                hash_bytes,
                case_id,
                module_id,
                ipfs_cid,
            ).build_transaction({
                "from": account.address,
                "nonce": nonce,
                "gas": 200000,
                "maxFeePerGas": w3.to_wei("35", "gwei"),
                "maxPriorityFeePerGas": w3.to_wei("30", "gwei"),
            })

            signed = w3.eth.account.sign_transaction(tx, self.private_key)
            raw_tx = getattr(signed, "raw_transaction", None) or signed.rawTransaction
            tx_hash_bytes = w3.eth.send_raw_transaction(raw_tx)
            tx_hash_hex = tx_hash_bytes.hex()
            
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=30)
            
            return AnchorResult(
                success=receipt.status == 1,
                network=self.network_name,
                tx_hash=tx_hash_hex,
                block_number=receipt.blockNumber,
                contract_address=self.contract_address,
                explorer_url=f"{self.explorer_base_url}/tx/{tx_hash_hex}",
                timestamp=now_iso,
            )
        except Exception as exc:
            logger.error(f"Failed to anchor on {self.network_name}: {exc}")
            return AnchorResult(
                success=False,
                network=self.network_name,
                tx_hash="",
                contract_address=self.contract_address,
                explorer_url="",
                timestamp=now_iso,
                error=str(exc),
            )


class MockBlockchainAdapter(BlockchainAdapter):
    """In-memory deterministic mock for offline test suites."""

    def get_network_name(self) -> str:
        return "mock-chain"

    def anchor_hash(self, evidence_hash: str, case_id: str, module_id: str, ipfs_cid: str) -> AnchorResult:
        import datetime
        mock_tx = "0x" + os.urandom(32).hex()
        return AnchorResult(
            success=True,
            network="mock-chain",
            tx_hash=mock_tx,
            block_number=1337,
            contract_address="0x0000000000000000000000000000000000000000",
            explorer_url=f"https://mockscan.io/tx/{mock_tx}",
            timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
        )


def get_blockchain_adapter(network: str | None = None) -> BlockchainAdapter:
    """Factory creating the appropriate blockchain adapter from env config."""
    net = (network or os.getenv("BLOCKCHAIN_NETWORK", "polygon")).lower()
    
    if net in {"polygon", "mumbai", "amoy", "polygon_mainnet"}:
        return Web3BlockchainAdapter(
            network_name="polygon",
            rpc_url=os.getenv("POLYGON_RPC_URL", "https://rpc-amoy.polygon.technology/"),
            private_key=os.getenv("PRIVATE_KEY", ""),
            contract_address=os.getenv("EVIDENCE_REGISTRY_ADDRESS", ""),
            explorer_base_url=os.getenv("EXPLORER_URL", "https://amoy.polygonscan.com"),
        )
    elif net in {"ethereum", "sepolia", "mainnet"}:
        return Web3BlockchainAdapter(
            network_name="ethereum",
            rpc_url=os.getenv("ETH_RPC_URL", "https://rpc.sepolia.org"),
            private_key=os.getenv("PRIVATE_KEY", ""),
            contract_address=os.getenv("EVIDENCE_REGISTRY_ADDRESS", ""),
            explorer_base_url=os.getenv("EXPLORER_URL", "https://sepolia.etherscan.io"),
        )
    elif net in {"arbitrum", "arbitrum_sepolia"}:
        return Web3BlockchainAdapter(
            network_name="arbitrum",
            rpc_url=os.getenv("ARBITRUM_RPC_URL", "https://sepolia-rollup.arbitrum.io/rpc"),
            private_key=os.getenv("PRIVATE_KEY", ""),
            contract_address=os.getenv("EVIDENCE_REGISTRY_ADDRESS", ""),
            explorer_base_url=os.getenv("EXPLORER_URL", "https://sepolia.arbiscan.io"),
        )
    elif net == "mock":
        return MockBlockchainAdapter()
    
    # Default to polygon adapter
    return Web3BlockchainAdapter(
        network_name=net,
        rpc_url=os.getenv("BLOCKCHAIN_RPC_URL", ""),
        private_key=os.getenv("PRIVATE_KEY", ""),
        contract_address=os.getenv("EVIDENCE_REGISTRY_ADDRESS", ""),
        explorer_base_url=os.getenv("EXPLORER_URL", "https://polygonscan.com"),
    )
