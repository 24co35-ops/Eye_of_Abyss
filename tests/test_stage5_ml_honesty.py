"""Stage 5: Honest ML tests verifying checkpoints, heuristic mode, and determinism."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import networkx as nx
import numpy as np
import torch


def test_voiceguard_uncheckpointed_emits_heuristic_with_none_confidence(monkeypatch):
    import services.voiceguard.inference.model as im
    from services.voiceguard.preprocessing import N_MFCC, SAMPLE_RATE, WINDOW_SAMPLES
    import librosa

    monkeypatch.delenv("VOICEGUARD_SPOOF_MODEL", raising=False)
    monkeypatch.delenv("VOICEGUARD_ECAPA_WEIGHTS", raising=False)
    im.load_models()

    waveform = np.sin(2 * np.pi * 440 * np.arange(WINDOW_SAMPLES) / SAMPLE_RATE).astype(np.float32)
    win = {
        "start_sec": 0.0,
        "end_sec": 2.0,
        "waveform": waveform,
        "mfcc": librosa.feature.mfcc(y=waveform, sr=SAMPLE_RATE, n_mfcc=N_MFCC),
        "mel": librosa.feature.melspectrogram(y=waveform, sr=SAMPLE_RATE, n_mels=128),
        "flatness": librosa.feature.spectral_flatness(y=waveform),
    }
    res = im.infer_window(win, model_choice="ensemble")
    assert res.mode == "heuristic"
    assert res.p_branch_a is None
    assert res.p_branch_b is None

    agg = im.aggregate_windows([res], model_choice="ensemble")
    assert agg.mode == "heuristic"
    assert agg.confidence is None
    assert agg.confidence_tier == "unknown"
    assert agg.model_hash == "none"


def test_voiceguard_loaded_ecapa_checkpoint_emits_live_with_model_hash(tmp_path, monkeypatch):
    import librosa
    import services.voiceguard.inference.model as im
    from services.voiceguard.preprocessing import N_MFCC, SAMPLE_RATE, WINDOW_SAMPLES
    from shared.checkpoints import write_checkpoint_manifest

    ckpt = tmp_path / "ecapa_test.pt"
    torch.save(im.ECAPATDNN(in_channels=40, channels=128, num_classes=4).state_dict(), ckpt)
    write_checkpoint_manifest(ckpt, model_id="ecapa-tdnn", version="1.0.0", metrics={"eer": 0.04})

    monkeypatch.delenv("VOICEGUARD_SPOOF_MODEL", raising=False)
    monkeypatch.setenv("VOICEGUARD_ECAPA_WEIGHTS", str(ckpt))
    try:
        im.load_models()
        waveform = np.sin(2 * np.pi * 440 * np.arange(WINDOW_SAMPLES) / SAMPLE_RATE).astype(np.float32)
        win = {
            "start_sec": 0.0,
            "end_sec": 2.0,
            "waveform": waveform,
            "mfcc": librosa.feature.mfcc(y=waveform, sr=SAMPLE_RATE, n_mfcc=N_MFCC),
            "mel": librosa.feature.melspectrogram(y=waveform, sr=SAMPLE_RATE, n_mels=128),
            "flatness": librosa.feature.spectral_flatness(y=waveform),
        }
        res = im.infer_window(win, model_choice="ecapa_tdnn")
        assert res.mode == "live"
        assert res.p_branch_b is not None
        agg = im.aggregate_windows([res], model_choice="ecapa_tdnn")
        assert agg.mode == "live"
        assert isinstance(agg.confidence, float)
        assert agg.model_hash.startswith("sha256:")
    finally:
        monkeypatch.delenv("VOICEGUARD_ECAPA_WEIGHTS", raising=False)
        im.load_models()


def test_shadowtrace_dimensions_reconciled_and_single_syntactic():
    import inspect
    from services.shadowtrace.stylometry import features

    assert features.TOTAL_DIM == features.FINGERPRINT_DIM == 653
    # Ensure no norm % 1.0 remains in VoiceGuard either
    import services.voiceguard.inference.model as im
    assert "norm % 1.0" not in inspect.getsource(im)
    # Single syntactic_features definition outputting 9 dims
    assert len(features.syntactic_features("Hello world! Testing sentence two.")) == 9


def test_chaineye_unloaded_models_emit_heuristic_none_confidence():
    from services.chaineye.gnn.inference import GNNInferenceService
    from services.chaineye.prediction.features import WithdrawalFeatures
    from services.chaineye.prediction.model import WithdrawalPredictor

    gnn = GNNInferenceService(weights_path=None)
    assert not gnn.checkpoint_loaded
    G = nx.DiGraph()
    G.add_edge("0xunknownsender11111111111111111111111111", "0xunknownreceiver222222222222222222222222")
    out = gnn.classify_graph(G, "0xunknownsender11111111111111111111111111", set())
    assert out["mode"] == "heuristic"
    assert out["root_category"] == "unknown"
    assert out["confidence"] is None

    pred = WithdrawalPredictor()
    res = pred.predict(
        WithdrawalFeatures(
            inflow_amount_usd=25000.0,
            wallet_age_days=5.0,
            dormancy_hours=2.0,
            complaint_lag_hours=4.0,
            historical_peak_hour=14,
            peeling_hop_count=2,
            mixer_used_flag=0.0,
            tx_velocity_per_hour=1.0,
        )
    )
    assert res.mode == "heuristic"
    assert res.confidence is None
    assert res.freeze_urgency == "UNKNOWN"


def test_unsigned_and_tampered_checkpoints_rejected_to_heuristic(tmp_path, monkeypatch):
    """Unsigned or tampered checkpoint files must be rejected with fallback to heuristic mode."""
    import services.voiceguard.inference.model as im
    from services.chaineye.gnn.inference import GNNInferenceService
    from shared.checkpoints import audit_configured_checkpoints, verify_checkpoint, write_checkpoint_manifest

    # 1. Unsigned weights file (no .manifest.json)
    unsigned = tmp_path / "unsigned_ecapa.pt"
    torch.save(im.ECAPATDNN(in_channels=40, channels=128, num_classes=4).state_dict(), unsigned)
    assert verify_checkpoint(unsigned).ok is False

    monkeypatch.setenv("VOICEGUARD_ECAPA_WEIGHTS", str(unsigned))
    im.load_models()
    assert im.get_device_info()["mode"] == "heuristic"

    # 2. Signed then tampered weights file
    write_checkpoint_manifest(unsigned, model_id="ecapa-tdnn")
    assert verify_checkpoint(unsigned).ok is True
    unsigned.write_bytes(b"corrupted-tampered-bytes")
    ver = verify_checkpoint(unsigned)
    assert ver.ok is False
    assert "mismatch" in ver.reason

    # 3. ChainEye GNN rejects tampered checkpoint and stays heuristic
    gnn_ckpt = tmp_path / "gnn.pt"
    gnn_ckpt.write_bytes(b"initial-weights")
    write_checkpoint_manifest(gnn_ckpt, model_id="graphsage-v1")
    gnn_ckpt.write_bytes(b"tampered-weights")
    svc = GNNInferenceService(weights_path=str(gnn_ckpt))
    assert svc.checkpoint_loaded is False
    assert svc.model_hash == "none"

    audit = audit_configured_checkpoints()
    assert audit["VOICEGUARD_ECAPA_WEIGHTS"]["verified"] is False
    assert audit["VOICEGUARD_ECAPA_WEIGHTS"]["mode"] == "heuristic"
    monkeypatch.delenv("VOICEGUARD_ECAPA_WEIGHTS", raising=False)
    im.load_models()


def test_eval_harness_computes_eer_macro_f1_and_mae(tmp_path):
    """data-pipeline/eval_harness.py produces exact EER, macro-F1, and MAE metrics."""
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location("eval_harness", "data-pipeline/eval_harness.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ds = {
        "voiceguard": {"y_true": [0, 0, 1, 1], "y_score": [0.1, 0.2, 0.8, 0.9]},
        "shadowtrace": {"y_true": ["a", "a", "b", "b"], "y_pred": ["a", "b", "b", "b"]},
        "chaineye": {"y_true": [4.0, 8.0], "y_pred": [5.0, 6.0]},
    }
    in_p = tmp_path / "eval_in.json"
    in_p.write_text(json.dumps(ds), encoding="utf-8")
    out_p = tmp_path / "eval_out.json"
    assert mod.main(["--input", str(in_p), "--output", str(out_p)]) == 0
    rep = json.loads(out_p.read_text(encoding="utf-8"))
    assert rep["models"]["voiceguard"]["eer"] == 0.0
    assert 0.7 < rep["models"]["shadowtrace"]["macro_f1"] < 0.75
    assert rep["models"]["chaineye"]["mae"] == 1.5


