"""ShadowTrace in-process evidence module.

Performs stylometric fingerprinting and dark web criminal actor attribution.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

from eoa.core.interfaces import AnalysisError, EvidenceModule, ModuleInput, compute_canonical_evidence_hash
from shared.canonical import CANONICALIZATION_VERSION
from shared.provenance import Provenance
from shared.schemas import Artifact, EvidenceObject

logger = logging.getLogger("eoa.shadowtrace")


class ShadowTraceModule:
    """In-process ShadowTrace linguistic & stylometric forensics module."""

    def __init__(self):
        self._initialized = False

    @property
    def module_id(self) -> str:
        return "shadowtrace"

    @property
    def description(self) -> str:
        return "Dark web linguistic profiling and actor persona attribution"

    async def is_ready(self) -> bool:
        if not self._initialized:
            try:
                from services.shadowtrace.corpus import get_all_profiles, load_synthetic_corpus
                profiles = get_all_profiles()
                if not profiles:
                    load_synthetic_corpus(30)
                self._initialized = True
            except Exception as exc:
                logger.warning(f"ShadowTrace corpus initialization warning: {exc}")
                return False
        return True

    async def analyze(self, input_data: ModuleInput) -> EvidenceObject:
        """Run stylometric attribution in-process."""
        sample_text = (input_data.text_sample or "").strip()
        if not sample_text:
            raise AnalysisError(self.module_id, "Missing required text input (provide text_sample)")

        await self.is_ready()

        loop = asyncio.get_event_loop()

        def _attribute():
            from services.shadowtrace.stylometry import extract_fingerprint, lexical_features, syntactic_features
            from services.shadowtrace.stylometry.vectorstore import knn_search
            from services.shadowtrace.temporal.analysis import temporal_profile

            # 1. Stylometric extraction
            query_vec = extract_fingerprint(sample_text)
            top_matches = knn_search(query_vec, k=input_data.k_matches or 5)

            # 2. Temporal analysis if timestamps provided
            if input_data.timestamps:
                temporal_res = temporal_profile(input_data.timestamps)
            else:
                matched_tz = "UTC+0"
                if top_matches and top_matches[0].get("metadata", {}).get("timezone"):
                    matched_tz = top_matches[0]["metadata"]["timezone"]
                temporal_res = {
                    "histogram": [0.0] * 24,
                    "peak_hour_utc": 0,
                    "trough_hour_utc": 0,
                    "dominant_period_hours": 24.0,
                    "diurnal_strength": 0.0,
                    "timezone_estimate": matched_tz,
                    "sample_count": 0,
                }

            lex = lexical_features(sample_text)
            syn = syntactic_features(sample_text)
            return query_vec, top_matches, temporal_res, lex, syn

        try:
            query_vec, top_matches, temporal_res, lex, syn = await loop.run_in_executor(None, _attribute)
        except Exception as exc:
            raise AnalysisError(self.module_id, f"Stylometric analysis failed: {exc}", exc)

        # 3. Determine attribution honestly (heuristic k-NN cosine similarity, confidence=None)
        if top_matches:
            top_match = top_matches[0]
            similarity = float(top_match.get("similarity", 0.0))
            matched_actor_id = top_match.get("actor_id")
            matched_handle = top_match.get("handle")
            archetype = top_match.get("metadata", {}).get("archetype", "unknown")
        else:
            top_match = None
            similarity = 0.0
            matched_actor_id = None
            matched_handle = "unattributed"
            archetype = "unknown"

        verdict_code = "HEURISTIC_NEAREST_CLUSTER" if similarity >= 0.75 else "UNATTRIBUTED"
        tier: Literal["high", "medium", "low", "unknown"] = "unknown"
        verdict_text = (
            f"[HEURISTIC] Nearest corpus cluster: {matched_handle} ({archetype}, cosine={similarity:.3f}) — uncalibrated without trained verifier"
            if top_matches
            else "[HEURISTIC] Text sample does not match any known actor cluster"
        )

        now = datetime.now(timezone.utc)
        case_uuid = input_data.case_id or uuid4()

        payload = {
            "text_length": len(sample_text),
            "word_count": len(sample_text.split()),
            "top_similarity": round(similarity, 4),
            "top_match": top_match,
            "all_matches": top_matches[:5],
            "temporal_profile": temporal_res,
            "stylometric_summary": {
                "ttr": round(float(lex[0]), 4),
                "avg_word_length": round(float(lex[1]), 4),
                "hapax_ratio": round(float(lex[2]), 4),
                "yules_k": round(float(lex[3]), 4),
                "avg_sentence_len": round(float(syn[0]), 4),
            },
        }

        artifacts = [
            Artifact(
                filename="stylometry_fingerprint.json",
                file_type="application/json",
                description="Stylometric feature vector and linguistic profile",
            )
        ]

        from services.shadowtrace.stylometry import active_vector_spec
        ev = EvidenceObject(
            evidence_id=uuid4(),
            case_id=case_uuid,
            module_id=self.module_id,
            created_at=now,
            created_by=input_data.officer_id,
            verdict=verdict_text,
            verdict_code=verdict_code,
            confidence=None,
            confidence_tier=tier,
            payload=payload,
            provenance=Provenance(
                mode="heuristic",
                provider="shadowtrace.stylometry",
                model_id=active_vector_spec(),
                model_hash="none",
                canonicalization_version=CANONICALIZATION_VERSION,
                tool_version="1.0.0",
            ),
            canonicalization_version=CANONICALIZATION_VERSION,
            artifacts=artifacts,
            submitted_by=input_data.officer_id,
            submitted_at=now,
        )

        ev_dict = ev.model_dump(mode="json")
        ev.hash_sha256 = compute_canonical_evidence_hash(ev_dict)
        return ev
