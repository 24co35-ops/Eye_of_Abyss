"""VoiceGuard in-process evidence module.

Performs AI voice deepfake detection via DistilWav2Vec2 + ECAPA-TDNN ensemble.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import UUID, uuid4

from eoa.core.interfaces import AnalysisError, EvidenceModule, ModuleInput, compute_canonical_evidence_hash
from shared.canonical import CANONICALIZATION_VERSION
from shared.provenance import Provenance
from shared.schemas import Artifact, EvidenceObject

logger = logging.getLogger("eoa.voiceguard")


class VoiceGuardModule:
    """In-process VoiceGuard audio forensics module."""

    def __init__(self):
        self._models_loaded = False

    @property
    def module_id(self) -> str:
        return "voiceguard"

    @property
    def description(self) -> str:
        return "Real-time AI voice deepfake detection with DistilWav2Vec2 + ECAPA-TDNN ensemble"

    async def is_ready(self) -> bool:
        if not self._models_loaded:
            try:
                from services.voiceguard.inference import load_models
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, load_models)
                self._models_loaded = True
            except Exception as exc:
                logger.warning(f"VoiceGuard model initialization warning: {exc}")
                return False
        return True

    async def analyze(self, input_data: ModuleInput) -> EvidenceObject:
        """Run deepfake audio inference directly in-process."""
        # 1. Acquire raw audio bytes
        raw_audio: bytes | None = input_data.audio_bytes
        filename = "audio.wav"
        if not raw_audio and input_data.audio_path:
            p = Path(input_data.audio_path)
            if not p.exists():
                raise AnalysisError(self.module_id, f"Audio file not found: {input_data.audio_path}")
            filename = p.name
            raw_audio = p.read_bytes()

        if not raw_audio:
            raise AnalysisError(self.module_id, "Missing required audio input (provide audio_bytes or audio_path)")

        # 2. Content & Malware validation
        try:
            from shared.storage import scan_for_malware, validate_file_content
            validate_file_content(raw_audio, filename)
            scan_for_malware(raw_audio, filename)
        except Exception as exc:
            raise AnalysisError(self.module_id, f"Audio content validation failed: {exc}", exc)

        # 3. Ensure models loaded
        await self.is_ready()

        # 4. In-process preprocessing and inference in thread pool
        loop = asyncio.get_event_loop()

        def _infer():
            from services.voiceguard.inference import aggregate_windows, generate_artifacts, infer_window
            from services.voiceguard.preprocessing import preprocess

            windows = preprocess(raw_audio, filename)
            if not windows:
                raise ValueError("No valid audio windows could be extracted from input")

            model_choice = input_data.voice_model or "ensemble"
            window_results = [infer_window(w, model_choice=model_choice) for w in windows]
            audio_result = aggregate_windows(window_results, model_choice=model_choice)
            mfcc_b64, mel_b64 = generate_artifacts(windows)
            return windows, audio_result, mfcc_b64, mel_b64

        try:
            windows, audio_result, mfcc_b64, mel_b64 = await loop.run_in_executor(None, _infer)
        except Exception as exc:
            raise AnalysisError(self.module_id, f"Inference execution failed: {exc}", exc)

        # 5. Build Artifacts
        artifacts: list[Artifact] = []
        job_id = str(uuid4())

        # Audio artifact (data URI or local reference)
        audio_url = f"data:audio/wav;base64,{base64.b64encode(raw_audio[:1024*512]).decode('ascii')}"
        artifacts.append(Artifact(
            filename=f"{job_id}_original_audio.wav",
            file_type="audio/wav",
            description="Original input voice recording",
            storage_url=audio_url,
        ))

        if mel_b64:
            artifacts.append(Artifact(
                filename=f"{job_id}_spectrogram.png",
                file_type="image/png",
                description="Mel spectrogram formant analysis",
                storage_url=f"data:image/png;base64,{mel_b64}",
            ))

        if mfcc_b64:
            artifacts.append(Artifact(
                filename=f"{job_id}_mfcc.png",
                file_type="image/png",
                description="MFCC acoustic coefficients heatmap",
                storage_url=f"data:image/png;base64,{mfcc_b64}",
            ))

        # 6. Build canonical EvidenceObject
        now = datetime.now(timezone.utc)
        case_uuid = input_data.case_id or uuid4()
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

        payload = {
            "flagged_segments": audio_result.flagged_segments,
            "confidence_track": audio_result.confidence_track,
            "artifact_type": audio_result.artifact_type,
            "window_count": len(audio_result.confidence_track),
            "model_comparison": audio_result.model_comparison,
            "device_info": audio_result.device_info,
        }

        ev = EvidenceObject(
            evidence_id=uuid4(),
            case_id=case_uuid,
            module_id=self.module_id,
            created_at=now,
            created_by=input_data.officer_id,
            verdict=verdict_str,
            verdict_code=audio_result.verdict_code,
            confidence=audio_result.confidence,
            confidence_tier=audio_result.confidence_tier,
            payload=payload,
            provenance=Provenance(
                mode=audio_result.mode,
                provider=f"voiceguard.{input_data.voice_model}",
                model_id=audio_result.model_id,
                model_hash=audio_result.model_hash,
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

