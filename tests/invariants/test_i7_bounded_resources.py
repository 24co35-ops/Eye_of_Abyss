"""I7: Bounded in-memory state — TTL + max size + no raw uploaded audio retained."""

from __future__ import annotations

import io
import struct
import wave
from uuid import uuid4

from fastapi.testclient import TestClient


def _make_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<16000h", *([1000] * 16000)))
    return buf.getvalue()


def test_voiceguard_does_not_retain_raw_audio_and_store_is_bounded():
    """I7: VoiceGuard JobStore has max_entries/ttl and never keeps raw_data after request."""
    from services.voiceguard import main as vg_main
    from shared.auth import Role, create_access_token

    # Job store must expose bounded config (ttl + max_entries)
    assert hasattr(vg_main._jobs, "max_entries")
    assert hasattr(vg_main._jobs, "ttl_seconds")

    inv_tok = create_access_token(str(uuid4()), Role.INVESTIGATOR.value, "inv@test.local")
    with TestClient(vg_main.app) as client:
        r = client.post(
            "/analyze/file",
            files={"file": ("sample.wav", _make_wav_bytes(), "audio/wav")},
            headers={"Authorization": f"Bearer {inv_tok}"},
        )
        assert r.status_code in (200, 503)
        if r.status_code == 200:
            job_id = r.json()["job_id"]
            stored = vg_main._jobs.get(job_id)
            assert stored is not None
            assert "raw_data" not in stored
            assert "windows" not in stored


def test_chaineye_stores_are_bounded():
    """I7: ChainEye TRACE_JOBS and GRAPH_CACHE are bounded stores with TTL + max size."""
    from services.chaineye import main as ce_main

    assert hasattr(ce_main.TRACE_JOBS, "max_entries")
    assert hasattr(ce_main.TRACE_JOBS, "ttl_seconds")
    assert hasattr(ce_main.GRAPH_CACHE, "max_entries")
    assert hasattr(ce_main.GRAPH_CACHE, "ttl_seconds")

