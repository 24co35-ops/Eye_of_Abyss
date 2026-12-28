"""Structured provenance metadata for every forensic evidence object."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ProvenanceMode = Literal["live", "simulated", "heuristic"]


class Provenance(BaseModel):
    """Records how an evidence object or inference result was produced."""

    mode: ProvenanceMode = Field(
        ...,
        description="Execution mode: 'live' (verified model/provider), 'simulated', or 'heuristic'.",
    )
    provider: str = Field(..., min_length=1, description="Module or external data provider identifier.")
    model_id: str = Field(..., min_length=1, description="Model identifier or heuristic algorithm name.")
    model_hash: str = Field(
        default="none",
        min_length=1,
        description="SHA-256 of loaded model checkpoint, or 'none' for heuristic/non-checkpoint.",
    )
    canonicalization_version: str = Field(
        default="evidence-v1",
        min_length=1,
        description="Version tag of the canonical JSON hashing algorithm.",
    )
    tool_version: str = Field(
        default="1.0.0",
        min_length=1,
        description="Version of the emitting Eye of Abyss service or CLI.",
    )
    note: str | None = Field(default=None, description="Optional provenance context.")

