"""Unit tests for EOA in-process EvidenceModule interfaces and adapters (PR 1)."""

import io
import math
import struct
import wave
import pytest

from eoa.core.interfaces import AnalysisError, EvidenceModule, ModuleInput, compute_canonical_evidence_hash
from eoa.modules import ChainEyeModule, ShadowTraceModule, VoiceGuardModule, get_module, list_available_modules
from shared.schemas import EvidenceObject


def _generate_test_wav_bytes(duration_sec: float = 1.0, freq: float = 440.0) -> bytes:
    """Generate 16kHz mono PCM16 WAV audio in-memory."""
    buf = io.BytesIO()
    sample_rate = 16000
    num_samples = int(sample_rate * duration_sec)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [
            int(32767.0 * 0.5 * math.sin(2.0 * math.pi * freq * i / sample_rate))
            for i in range(num_samples)
        ]
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def test_module_protocol_compliance():
    """Verify that all three modules conform to the EvidenceModule protocol."""
    vg = VoiceGuardModule()
    st = ShadowTraceModule()
    ce = ChainEyeModule()

    assert isinstance(vg, EvidenceModule)
    assert isinstance(st, EvidenceModule)
    assert isinstance(ce, EvidenceModule)

    assert vg.module_id == "voiceguard"
    assert st.module_id == "shadowtrace"
    assert ce.module_id == "chaineye"


def test_registry_lookup():
    """Verify registry discovery and lookup."""
    modules = list_available_modules()
    assert "voiceguard" in modules
    assert "shadowtrace" in modules
    assert "chaineye" in modules

    vg = get_module("voiceguard")
    assert isinstance(vg, VoiceGuardModule)

    with pytest.raises(KeyError):
        get_module("nonexistent_module")


@pytest.mark.asyncio
async def test_voiceguard_in_process_analysis():
    """Verify VoiceGuard in-process execution with in-memory WAV audio."""
    vg = VoiceGuardModule()
    assert await vg.is_ready() is True

    wav_bytes = _generate_test_wav_bytes(duration_sec=1.0)
    inp = ModuleInput(audio_bytes=wav_bytes, officer_id="OFFICER_TEST")

    evidence = await vg.analyze(inp)
    assert isinstance(evidence, EvidenceObject)
    assert evidence.module_id == "voiceguard"
    assert evidence.provenance.mode == "heuristic"
    assert evidence.confidence is None
    assert evidence.confidence_tier == "unknown"
    assert evidence.hash_sha256.startswith("0x")
    assert len(evidence.hash_sha256) == 66
    assert len(evidence.artifacts) >= 1


@pytest.mark.asyncio
async def test_voiceguard_missing_input():
    vg = VoiceGuardModule()
    with pytest.raises(AnalysisError) as exc_info:
        await vg.analyze(ModuleInput())
    assert "Missing required audio input" in str(exc_info.value)


@pytest.mark.asyncio
async def test_shadowtrace_in_process_analysis():
    """Verify ShadowTrace in-process stylometric execution."""
    st = ShadowTraceModule()
    assert await st.is_ready() is True

    sample_text = (
        "Greetings to all members of the forum. We are updating the PGP key for escrow verification. "
        "Transactions must use multi-signature escrow going forward to avoid fraudulent claims."
    )
    inp = ModuleInput(text_sample=sample_text, officer_id="OFFICER_TEST")

    evidence = await st.analyze(inp)
    assert isinstance(evidence, EvidenceObject)
    assert evidence.module_id == "shadowtrace"
    assert evidence.provenance.mode == "heuristic"
    assert evidence.confidence is None
    assert evidence.verdict_code in ("HEURISTIC_NEAREST_CLUSTER", "UNATTRIBUTED")
    assert evidence.hash_sha256.startswith("0x")
    assert len(evidence.hash_sha256) == 66
    assert "stylometric_summary" in evidence.payload


@pytest.mark.asyncio
async def test_shadowtrace_missing_input():
    st = ShadowTraceModule()
    with pytest.raises(AnalysisError) as exc_info:
        await st.analyze(ModuleInput())
    assert "Missing required text input" in str(exc_info.value)


@pytest.mark.asyncio
async def test_chaineye_in_process_analysis():
    """Verify ChainEye in-process multi-hop trace execution."""
    ce = ChainEyeModule()
    assert await ce.is_ready() is True

    inp = ModuleInput(
        wallet_address="1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2",
        depth=2,
        officer_id="OFFICER_TEST",
    )

    evidence = await ce.analyze(inp)
    assert isinstance(evidence, EvidenceObject)
    assert evidence.module_id == "chaineye"
    assert evidence.verdict_code == "VASP_ATTRIBUTED"
    assert evidence.hash_sha256.startswith("0x")
    assert len(evidence.hash_sha256) == 66
    assert "gnn_classification" in evidence.payload
    assert "withdrawal_prediction" in evidence.payload


@pytest.mark.asyncio
async def test_chaineye_missing_input():
    ce = ChainEyeModule()
    with pytest.raises(AnalysisError) as exc_info:
        await ce.analyze(ModuleInput())
    assert "Missing required input" in str(exc_info.value)

