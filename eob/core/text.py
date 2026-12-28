"""Pure text stylometry fingerprinting and attribution wrapper."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from eob.core.canonical import CANONICALIZATION_VERSION, canonical_sha256
from eob.core.config import EOBConfig
from eob.core.errors import UsageError


def fingerprint(text: str, config: EOBConfig) -> dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        raise UsageError("Text input cannot be empty")

    from services.shadowtrace.stylometry.features import (
        FINGERPRINT_DIM,
        active_vector_spec,
        extract_fingerprint,
        lexical_features,
        syntactic_features,
    )

    vec = extract_fingerprint(clean)
    lex = lexical_features(clean)
    syn = syntactic_features(clean)
    return {
        "vector_dim": FINGERPRINT_DIM,
        "vector_spec": active_vector_spec(),
        "vector": [round(float(x), 6) for x in vec.tolist()],
        "lexical_features": {
            "ttr": round(float(lex[0]), 4),
            "avg_word_length": round(float(lex[1]), 4),
            "hapax_ratio": round(float(lex[2]), 4),
            "yules_k": round(float(lex[3]), 4),
        },
        "sentence_count": int(syn[3]),
    }


def attribute(
    text: str,
    config: EOBConfig,
    *,
    case_id: str | None = None,
    timestamps: list[str | int | float] | None = None,
    k: int = 5,
) -> dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        raise UsageError("Text input cannot be empty")

    from services.shadowtrace.corpus import get_all_profiles, load_synthetic_corpus
    from services.shadowtrace.stylometry.features import (
        FINGERPRINT_DIM,
        active_vector_spec,
        extract_fingerprint,
    )
    from services.shadowtrace.stylometry.vectorstore import knn_search
    from services.shadowtrace.temporal.analysis import temporal_profile
    from shared.provenance import Provenance
    from shared.schemas import Artifact, EvidenceObject

    if not get_all_profiles():
        load_synthetic_corpus(30)

    query_vec = extract_fingerprint(clean)
    top_matches = knn_search(query_vec, k=k)
    temporal_res = (
        temporal_profile(timestamps)
        if timestamps
        else {
            "histogram": [0.0] * 24,
            "peak_hour_utc": 0,
            "trough_hour_utc": 0,
            "dominant_period_hours": 24.0,
            "diurnal_strength": 0.0,
            "timezone_estimate": (
                top_matches[0].get("metadata", {}).get("timezone", "UTC+0") if top_matches else "UTC+0"
            ),
            "sample_count": 0,
        }
    )

    if top_matches:
        top_match = top_matches[0]
        top_sim = float(top_match["similarity"])
        matched_handle = top_match["handle"]
        archetype = top_match.get("metadata", {}).get("archetype", "unknown")
        matched_id = top_match["actor_id"]
    else:
        top_sim = 0.0
        matched_handle = "unattributed"
        archetype = "unknown"
        matched_id = None

    verdict_code = "HEURISTIC_NEAREST_CLUSTER" if top_sim >= 0.75 else "UNATTRIBUTED"
    verdict = (
        f"[HEURISTIC] Nearest corpus cluster: {matched_handle} ({archetype}, cosine={top_sim:.3f}) "
        "— uncalibrated without trained verifier"
        if top_matches
        else "[HEURISTIC] Text sample does not match any known actor cluster"
    )

    now = datetime.now(UTC)
    case_uuid = UUID(case_id) if case_id else uuid4()
    spec = active_vector_spec()
    ev = EvidenceObject(
        evidence_id=uuid4(),
        case_id=case_uuid,
        module_id="shadowtrace",
        created_at=now,
        created_by=config.officer_id,
        verdict=verdict,
        verdict_code=verdict_code,
        confidence=None,
        confidence_tier="unknown",
        payload={
            "matched_actor_id": matched_id,
            "matched_handle": matched_handle,
            "archetype": archetype,
            "top_similarity": round(top_sim, 4),
            "top_matches": top_matches,
            "temporal_profile": temporal_res,
            "fingerprint_dim": FINGERPRINT_DIM,
            "vector_spec": spec,
            "text_sample_snippet": clean[:120],
        },
        provenance=Provenance(
            mode="heuristic",
            provider="shadowtrace.stylometry",
            model_id=spec,
            model_hash="none",
            canonicalization_version=CANONICALIZATION_VERSION,
            tool_version="0.2.0",
        ),
        canonicalization_version=CANONICALIZATION_VERSION,
        artifacts=[
            Artifact(
                filename="stylometry_fingerprint.json",
                file_type="application/json",
                description="Stylometric fingerprint attribution report",
            )
        ],
        submitted_by=config.officer_id,
        submitted_at=now,
    )
    ev_dict = ev.model_dump(mode="json")
    ev_dict["hash_sha256"] = canonical_sha256(ev_dict)
    return ev_dict

