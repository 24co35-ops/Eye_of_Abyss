"""VoiceGuard — dual-branch inference + honest heuristic fallback.

Branch A: Spoof-detection Transformer checkpoint (only if VOICEGUARD_SPOOF_MODEL is set).
Branch B: ECAPA-TDNN artifact classifier (only if VOICEGUARD_ECAPA_WEIGHTS checkpoint exists).
When no verified checkpoint is loaded, runs acoustic spectral screening in explicit
mode="heuristic" with confidence=None and confidence_tier="unknown".
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

logger = logging.getLogger(__name__)

# Thresholds used to map acoustic score -> coarse screening bucket
THRESHOLD_SYNTHETIC = 0.72
THRESHOLD_UNCERTAIN_LOW = 0.45

# Fusion weights when both checkpoints are loaded
WEIGHT_A = 0.6
WEIGHT_B = 0.4

_DEVICE: torch.device | None = None
_wav2vec_pipeline = None
_wav2vec_model = None
_wav2vec_processor = None
_ecapa_model = None

_wav2vec_checkpoint_loaded = False
_ecapa_checkpoint_loaded = False
_loaded_model_id = "acoustic-spectral-heuristic"
_loaded_model_hash = "none"


def get_device_info() -> dict[str, Any]:
    """Returns device runtime info and clear CPU fallback / CUDA status."""
    cuda_avail = torch.cuda.is_available()
    dev = _device()
    return {
        "device": str(dev),
        "cuda_available": cuda_avail,
        "device_name": torch.cuda.get_device_name(0) if cuda_avail else "CPU Fallback (Host Processor)",
        "mode": "live" if (_wav2vec_checkpoint_loaded or _ecapa_checkpoint_loaded) else "heuristic",
        "model_id": _loaded_model_id,
        "model_hash": _loaded_model_hash,
        "status_message": (
            f"VoiceGuard running on GPU acceleration ({torch.cuda.get_device_name(0)})"
            if cuda_avail
            else "VoiceGuard running on graceful CPU fallback (CUDA GPU unavailable)"
        ),
    }


def _device() -> torch.device:
    global _DEVICE
    if _DEVICE is None:
        if torch.cuda.is_available():
            _DEVICE = torch.device("cuda")
            logger.info("VoiceGuard initialized with GPU acceleration: %s", torch.cuda.get_device_name(0))
        else:
            _DEVICE = torch.device("cpu")
            logger.info("VoiceGuard initialized with graceful CPU fallback (GPU not available).")
    return _DEVICE


# ── ECAPA-TDNN Neural Architecture ──────────────────────────────────────────

class SEBlock(nn.Module):
    """Squeeze-and-Excitation block for ECAPA-TDNN channel attention."""

    def __init__(self, channels: int, reduction: int = 4):
        super().__init__()
        self.fc1 = nn.Linear(channels, channels // reduction)
        self.fc2 = nn.Linear(channels // reduction, channels)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        b, c, _ = x.shape
        w = torch.mean(x, dim=2)
        w = F.relu(self.fc1(w))
        w = torch.sigmoid(self.fc2(w)).view(b, c, 1)
        return x * w


class ECAPATDNN(nn.Module):
    """ECAPA-TDNN acoustic feature extractor and 4-class artifact classifier."""

    def __init__(self, in_channels: int = 40, channels: int = 128, num_classes: int = 4):
        super().__init__()
        self.conv1 = nn.Conv1d(in_channels, channels, kernel_size=5, padding=2)
        self.se1 = SEBlock(channels)
        self.conv2 = nn.Conv1d(channels, channels, kernel_size=3, dilation=2, padding=2)
        self.se2 = SEBlock(channels)
        self.conv3 = nn.Conv1d(channels, channels, kernel_size=3, dilation=3, padding=3)
        self.se3 = SEBlock(channels)
        self.mfa = nn.Conv1d(channels * 3, channels * 2, kernel_size=1)
        self.fc = nn.Sequential(
            nn.Linear(channels * 4, 128),
            nn.LayerNorm(128),
            nn.ReLU(),
            nn.Linear(128, num_classes),
        )
        self.eval()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        orig_dim = x.dim()
        if orig_dim == 1:
            x = x.unsqueeze(0).unsqueeze(-1)
        elif orig_dim == 2:
            if x.shape[0] == 40:
                x = x.unsqueeze(0)
            else:
                x = x.unsqueeze(-1)

        x1 = F.relu(self.conv1(x))
        x1 = self.se1(x1)
        x2 = F.relu(self.conv2(x1))
        x2 = self.se2(x2)
        x3 = F.relu(self.conv3(x2))
        x3 = self.se3(x3)
        cat = torch.cat([x1, x2, x3], dim=1)
        mfa = F.relu(self.mfa(cat))
        mean = torch.mean(mfa, dim=2)
        std = torch.std(mfa, dim=2) + 1e-6 if mfa.shape[2] > 1 else torch.zeros_like(mean)
        stat_pool = torch.cat([mean, std], dim=1)
        logits = self.fc(stat_pool)
        out = torch.softmax(logits, dim=-1)
        if orig_dim == 1:
            return out.squeeze(0)
        return out


# Backward-compatible class alias for architecture tests
ECAPAStub = ECAPATDNN


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def load_models() -> None:
    """Load verified spoof-detection checkpoints if configured; otherwise stay heuristic."""
    global _wav2vec_pipeline, _ecapa_model, _wav2vec_model, _wav2vec_processor
    global _wav2vec_checkpoint_loaded, _ecapa_checkpoint_loaded
    global _loaded_model_id, _loaded_model_hash

    dev = _device()
    _wav2vec_checkpoint_loaded = False
    _ecapa_checkpoint_loaded = False
    _wav2vec_model = None
    _wav2vec_processor = None
    _wav2vec_pipeline = None
    _ecapa_model = None
    _loaded_model_id = "acoustic-spectral-heuristic"
    _loaded_model_hash = "none"

    loaded_ids: list[str] = []
    loaded_hashes: list[str] = []

    # 1. Branch A: only load an explicit spoof-detection checkpoint with verified manifest
    from shared.checkpoints import verify_checkpoint

    spoof_model = os.environ.get("VOICEGUARD_SPOOF_MODEL", "").strip()
    if spoof_model:
        ver_a = verify_checkpoint(spoof_model)
        if not ver_a.ok:
            logger.warning("VOICEGUARD_SPOOF_MODEL rejected (%s); Branch A disabled.", ver_a.reason)
        else:
            try:
                from transformers import (
                    AutoFeatureExtractor,
                    AutoModelForAudioClassification,
                )
                _wav2vec_processor = AutoFeatureExtractor.from_pretrained(spoof_model)
                _wav2vec_model = AutoModelForAudioClassification.from_pretrained(spoof_model)
                _wav2vec_model.to(dev)
                _wav2vec_model.eval()
                _wav2vec_checkpoint_loaded = True
                loaded_ids.append(spoof_model)
                loaded_hashes.append(ver_a.model_hash)
                logger.info("Branch A verified spoof checkpoint loaded: %s (%s)", spoof_model, ver_a.model_hash)
            except Exception as exc:
                logger.warning("Configured VOICEGUARD_SPOOF_MODEL (%s) failed to load (%s); Branch A disabled.", spoof_model, exc)
                _wav2vec_model = None
                _wav2vec_processor = None
                _wav2vec_checkpoint_loaded = False

    # 2. Branch B: only use ECAPA-TDNN when verified checkpoint weights & manifest exist on disk
    ecapa_weights = os.environ.get("VOICEGUARD_ECAPA_WEIGHTS", "").strip()
    if ecapa_weights:
        ver_b = verify_checkpoint(ecapa_weights)
        if not ver_b.ok:
            logger.warning("VOICEGUARD_ECAPA_WEIGHTS rejected (%s); Branch B disabled.", ver_b.reason)
        else:
            try:
                ecapa_path = Path(ecapa_weights)
                model = ECAPATDNN(in_channels=40, channels=128, num_classes=4).to(dev)
                state = torch.load(ecapa_path, map_location=dev, weights_only=True)
                model.load_state_dict(state)
                model.eval()
                _ecapa_model = model
                _ecapa_checkpoint_loaded = True
                loaded_ids.append("ecapa-tdnn")
                loaded_hashes.append(ver_b.model_hash)
                logger.info("Branch B verified ECAPA-TDNN weights loaded from %s", ecapa_path)
            except Exception as exc:
                logger.warning("Configured VOICEGUARD_ECAPA_WEIGHTS failed to load (%s); Branch B disabled.", exc)
                _ecapa_model = None
                _ecapa_checkpoint_loaded = False

    if loaded_ids:
        _loaded_model_id = "+".join(loaded_ids)
        _loaded_model_hash = "|".join(loaded_hashes)
    else:
        logger.info("No VoiceGuard ML checkpoints configured; operating in honest spectral heuristic mode.")


# ── Per-window inference ─────────────────────────────────────────────────────

def _spectral_heuristic(waveform: np.ndarray) -> float:
    """Deterministic spectral flatness + rolloff acoustic heuristic ∈ [0.05, 0.95]."""
    import librosa
    flatness = float(librosa.feature.spectral_flatness(y=waveform).mean())
    rolloff = float(librosa.feature.spectral_rolloff(y=waveform, sr=16_000).mean() / 8000.0)
    return float(np.clip(flatness * 18.0 + (1.0 - rolloff) * 0.25, 0.05, 0.95))


def _branch_a(waveform: np.ndarray) -> float | None:
    """Returns P(synthetic) ∈ [0,1] only when a verified spoof-detection checkpoint is loaded."""
    if not _wav2vec_checkpoint_loaded:
        return None
    dev = _device()
    if _wav2vec_model is not None and _wav2vec_processor is not None:
        try:
            inputs = _wav2vec_processor(
                waveform, sampling_rate=16_000, return_tensors="pt"
            ).to(dev)
            with torch.no_grad():
                logits = _wav2vec_model(**inputs).logits
                probs = torch.softmax(logits, dim=-1).cpu().numpy()[0]
            if len(probs) >= 2:
                return float(np.clip(probs[-1] if len(probs) == 2 else np.max(probs[1:]), 0.05, 0.98))
        except Exception as e:
            logger.debug("Spoof checkpoint forward pass failed: %s", e)

    if _wav2vec_pipeline is not None:
        try:
            result = _wav2vec_pipeline(
                {"raw": waveform, "sampling_rate": 16_000},
                top_k=None,
            )
            scores = {r["label"].upper(): r["score"] for r in result}
            return float(scores.get("FAKE", scores.get("SYNTHETIC", 1.0 - scores.get("REAL", 0.5))))
        except Exception:
            pass
    return None


def _branch_b(mfcc: np.ndarray, waveform: np.ndarray) -> tuple[float, str] | None:
    """Returns (P(synthetic), artifact_type) only when verified ECAPA-TDNN weights are loaded."""
    if not _ecapa_checkpoint_loaded or not isinstance(_ecapa_model, nn.Module):
        return None
    dev = _device()
    labels = ["clean", "TTS", "voice_conv", "replay"]
    t_mfcc = torch.tensor(mfcc, dtype=torch.float32).unsqueeze(0).to(dev)
    with torch.no_grad():
        probs = _ecapa_model(t_mfcc).cpu().numpy()[0]
    p_syn = float(np.sum(probs[1:]))
    top_idx = int(np.argmax(probs))
    artifact = labels[top_idx] if top_idx != 0 else (labels[int(np.argmax(probs[1:])) + 1] if p_syn > 0.45 else "clean")
    return float(np.clip(p_syn, 0.05, 0.98)), artifact


@dataclass
class WindowResult:
    start_sec: float
    end_sec: float
    p_synthetic: float
    artifact_type: str  # TTS | voice_conv | replay | clean | spectral_heuristic
    verdict: Literal["real", "synthetic", "uncertain"]
    p_branch_a: float | None = None
    p_branch_b: float | None = None
    mode: Literal["live", "heuristic"] = "heuristic"


def infer_window(
    window: dict,
    model_choice: Literal["ensemble", "distilwav2vec2", "ecapa_tdnn", "heuristic"] = "ensemble",
) -> WindowResult:
    """Run verified checkpoints if loaded, otherwise honest spectral heuristic."""
    waveform: np.ndarray = window["waveform"]
    mfcc: np.ndarray = window["mfcc"]

    p_a = _branch_a(waveform)
    b_res = _branch_b(mfcc, waveform)
    p_b = b_res[0] if b_res is not None else None
    b_artifact = b_res[1] if b_res is not None else "spectral_heuristic"

    has_live_branch = (
        (model_choice == "distilwav2vec2" and p_a is not None)
        or (model_choice == "ecapa_tdnn" and p_b is not None)
        or (model_choice == "ensemble" and (p_a is not None or p_b is not None))
    )

    if model_choice == "heuristic" or not has_live_branch:
        mode: Literal["live", "heuristic"] = "heuristic"
        fused = _spectral_heuristic(waveform)
        artifact_type = "spectral_heuristic"
    elif model_choice == "distilwav2vec2":
        mode = "live"
        fused = p_a  # type: ignore[assignment]
        artifact_type = "spoof_transformer"
    elif model_choice == "ecapa_tdnn":
        mode = "live"
        fused = p_b  # type: ignore[assignment]
        artifact_type = b_artifact
    else:
        mode = "live"
        if p_a is not None and p_b is not None:
            fused = WEIGHT_A * p_a + WEIGHT_B * p_b
            artifact_type = b_artifact
        elif p_a is not None:
            fused = p_a
            artifact_type = "spoof_transformer"
        else:
            fused = p_b  # type: ignore[assignment]
            artifact_type = b_artifact

    if fused > THRESHOLD_SYNTHETIC:
        verdict: Literal["real", "synthetic", "uncertain"] = "synthetic"
    elif fused > THRESHOLD_UNCERTAIN_LOW:
        verdict = "uncertain"
    else:
        verdict = "real"
        artifact_type = "clean"

    return WindowResult(
        start_sec=window["start_sec"],
        end_sec=window["end_sec"],
        p_synthetic=round(fused, 4),
        artifact_type=artifact_type,
        verdict=verdict,
        p_branch_a=round(p_a, 4) if p_a is not None else None,
        p_branch_b=round(p_b, 4) if p_b is not None else None,
        mode=mode,
    )


@dataclass
class AudioResult:
    verdict: Literal["real", "synthetic", "uncertain"]
    verdict_code: str
    confidence: float | None
    confidence_tier: Literal["high", "medium", "low", "unknown"]
    flagged_segments: list[dict]
    confidence_track: list[float]
    artifact_type: str
    model_comparison: dict[str, float | None]
    device_info: dict[str, Any] = field(default_factory=get_device_info)
    mode: Literal["live", "heuristic"] = "heuristic"
    model_id: str = "acoustic-spectral-heuristic"
    model_hash: str = "none"


def aggregate_windows(
    window_results: list[WindowResult],
    model_choice: str = "ensemble",
) -> AudioResult:
    """Aggregate per-window results. In heuristic mode, emit confidence=None (never uncalibrated probabilities)."""
    if not window_results:
        return AudioResult(
            verdict="uncertain",
            verdict_code="UNCERTAIN",
            confidence=None,
            confidence_tier="unknown",
            flagged_segments=[],
            confidence_track=[],
            artifact_type="unknown",
            model_comparison={"ensemble": None, "distilwav2vec2": None, "ecapa_tdnn": None},
            mode="heuristic",
            model_id="acoustic-spectral-heuristic",
            model_hash="none",
        )

    is_live = all(w.mode == "live" for w in window_results) and (
        _wav2vec_checkpoint_loaded or _ecapa_checkpoint_loaded
    )
    scores = [w.p_synthetic for w in window_results]
    scores_a = [w.p_branch_a for w in window_results if w.p_branch_a is not None]
    scores_b = [w.p_branch_b for w in window_results if w.p_branch_b is not None]

    mean_score = float(np.mean(scores))
    max_score = float(np.max(scores))

    if max_score > THRESHOLD_SYNTHETIC:
        verdict: Literal["real", "synthetic", "uncertain"] = "synthetic"
    elif max_score > THRESHOLD_UNCERTAIN_LOW:
        verdict = "uncertain"
    else:
        verdict = "real"

    non_clean = [w.artifact_type for w in window_results if w.artifact_type != "clean"]
    artifact_type = max(set(non_clean), key=non_clean.count) if non_clean else "clean"

    verdict_code = {
        "synthetic": f"SYNTHETIC_{artifact_type.upper()}",
        "uncertain": "UNCERTAIN",
        "real": "REAL_CLEAN",
    }[verdict]

    flagged = [
        {
            "start_sec": w.start_sec,
            "end_sec": w.end_sec,
            "p_synthetic": w.p_synthetic if w.mode == "live" else None,
            "heuristic_score": w.p_synthetic,
            "type": w.artifact_type,
            "verdict": w.verdict,
        }
        for w in window_results
        if w.verdict != "real"
    ]

    if is_live:
        conf_val: float = round(
            float(np.clip(mean_score if verdict != "real" else (1.0 - mean_score), 0.0, 1.0)), 4
        )
        tier: Literal["high", "medium", "low", "unknown"] = (
            "high" if conf_val >= 0.8 else ("medium" if conf_val >= 0.5 else "low")
        )
        comparison: dict[str, float | None] = {
            "ensemble": round(mean_score, 4),
            "distilwav2vec2": round(float(np.mean(scores_a)), 4) if scores_a else None,
            "ecapa_tdnn": round(float(np.mean(scores_b)), 4) if scores_b else None,
        }
        return AudioResult(
            verdict=verdict,
            verdict_code=verdict_code,
            confidence=conf_val,
            confidence_tier=tier,
            flagged_segments=flagged,
            confidence_track=scores,
            artifact_type=artifact_type,
            model_comparison=comparison,
            device_info=get_device_info(),
            mode="live",
            model_id=_loaded_model_id,
            model_hash=_loaded_model_hash,
        )

    # Honest heuristic mode: never emit an uncalibrated ML confidence number
    return AudioResult(
        verdict=verdict,
        verdict_code=verdict_code,
        confidence=None,
        confidence_tier="unknown",
        flagged_segments=flagged,
        confidence_track=[],
        artifact_type=artifact_type,
        model_comparison={
            "ensemble": None,
            "distilwav2vec2": None,
            "ecapa_tdnn": None,
            "heuristic_mean": round(mean_score, 4),
        },
        device_info=get_device_info(),
        mode="heuristic",
        model_id="acoustic-spectral-heuristic",
        model_hash="none",
    )
