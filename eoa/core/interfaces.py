"""Core interfaces and contracts for standalone in-process EOA modules.

Adheres strictly to docs/EVIDENCE_CONTRACT.md.
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from typing import Any, Optional, Protocol, Union, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from shared.schemas import EvidenceObject


def compute_canonical_evidence_hash(payload: dict) -> str:
    """Compute deterministic SHA-256 hash per docs/EVIDENCE_CONTRACT.md §2."""
    keys_to_exclude = {"hash_sha256", "chain_anchor", "ipfs_cid", "cross_signals"}
    clean_dict = {k: v for k, v in payload.items() if k not in keys_to_exclude}
    canonical_json = json.dumps(clean_dict, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return "0x" + hashlib.sha256(canonical_json).hexdigest()


class AnalysisError(Exception):
    """Raised when an evidence module fails during in-process analysis."""

    def __init__(self, module_id: str, message: str, original_exception: Optional[Exception] = None):
        super().__init__(f"[{module_id}] {message}")
        self.module_id = module_id
        self.original_exception = original_exception


class ModuleInput(BaseModel):
    """Unified polymorphic input container for all forensic modules."""

    case_id: Optional[UUID] = None
    officer_id: str = "OFFICER_CLI"

    # VoiceGuard fields
    audio_bytes: Optional[bytes] = None
    audio_path: Optional[str] = None
    voice_model: str = "ensemble"  # ensemble, distilwav2vec2, ecapa_tdnn, heuristic

    # ShadowTrace fields
    text_sample: Optional[str] = None
    handle: Optional[str] = None
    actor_id: Optional[str] = None
    timestamps: Optional[list[Union[str, int, float]]] = None
    k_matches: int = 5

    # ChainEye fields
    wallet_address: Optional[str] = None
    tx_hash: Optional[str] = None
    chain: str = "auto"
    depth: int = 3

    # Additional execution metadata
    metadata: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class EvidenceModule(Protocol):
    """Protocol satisfied by every in-process forensic module."""

    @property
    def module_id(self) -> str:
        """Module identifier (e.g. 'voiceguard', 'shadowtrace', 'chaineye')."""
        ...

    @property
    def description(self) -> str:
        """Human-readable description of module capabilities."""
        ...

    async def is_ready(self) -> bool:
        """Verify models, corpora, or heuristic engines are initialized."""
        ...

    async def analyze(self, input_data: ModuleInput) -> EvidenceObject:
        """Execute forensic analysis in-process and return a canonical EvidenceObject."""
        ...
