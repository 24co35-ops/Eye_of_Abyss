"""Pure audio analysis wrapper with lazy heavy-ML imports."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from eob.core.canonical import CANONICALIZATION_VERSION, canonical_sha256
from eob.core.config import EOBConfig
from eob.core.errors import NotFoundError, UsageError


def analyze(
    audio_path: Path,
    config: EOBConfig,
    *,
    case_id: str | None = None,
    model_choice: Literal["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"] = "ensemble",
) -> dict[str, Any]:
    """Analyze an audio recording cleanly without global side effects."""
    p = Path(audio_path)
    if not p.is_file():
        raise NotFoundError(f"Audio file not found: {p}")
    raw_bytes = p.read_bytes()
    if not raw_bytes:
        raise UsageError(f"Audio file is empty: {p}")

    # Lazy import heavy acoustic + PyTorch libraries
    from services.voiceguard.inference import (
        aggregate_windows,
        infer_window,
        load_models,
    )
    from services.voiceguard.preprocessing import preprocess
    from shared.provenance import Provenance
    from shared.schemas import Artifact, EvidenceObject

    load_models()
    windows = preprocess(raw_bytes, p.name)
    if not windows:
        raise UsageError(f"No valid audio windows could be extracted from {p.name}")

    win_results = [infer_window(w, model_choice=model_choice) for w in windows]
    audio_result = aggregate_windows(win_results, model_choice=model_choice)

    now = datetime.now(UTC)
    case_uuid = UUID(case_id) if case_id else uuid4()

    if audio_result.confidence is None:
        verdict_str = (
            f"[HEURISTIC] Audio screening result: {audio_result.verdict.upper()} — "
            f"{audio_result.artifact_type} (no calibrated confidence without trained checkpoint)"
        )
    else:
        verdict_str = (
            f"{'Synthetic' if audio_result.verdict == 'synthetic' else 'Real'} voice — "
            f"{audio_result.artifact_type} ({audio_result.confidence * 100:.1f}% conf)"
        )

    ev = EvidenceObject(
        evidence_id=uuid4(),
        case_id=case_uuid,
        module_id="voiceguard",
        created_at=now,
        created_by=config.officer_id,
        verdict=verdict_str,
        verdict_code=audio_result.verdict_code,
        confidence=audio_result.confidence,
        confidence_tier=audio_result.confidence_tier,
        payload={
            "filename": p.name,
            "flagged_segments": audio_result.flagged_segments,
            "confidence_track": audio_result.confidence_track,
            "artifact_type": audio_result.artifact_type,
            "window_count": len(windows),
            "model_comparison": audio_result.model_comparison,
        },
        provenance=Provenance(
            mode=audio_result.mode,
            provider=f"voiceguard.{model_choice}",
            model_id=audio_result.model_id,
            model_hash=audio_result.model_hash,
            canonicalization_version=CANONICALIZATION_VERSION,
            tool_version="0.2.0",
        ),
        canonicalization_version=CANONICALIZATION_VERSION,
        artifacts=[Artifact(filename=p.name, file_type="audio/wav", description="Analyzed audio input")],
        submitted_by=config.officer_id,
        submitted_at=now,
    )
    ev_dict = ev.model_dump(mode="json")
    ev_dict["hash_sha256"] = canonical_sha256(ev_dict)
    return ev_dict

