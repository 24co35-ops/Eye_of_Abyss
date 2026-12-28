"""I2: Provenance — every evidence object carries structured provenance and consumers render mode."""

from __future__ import annotations

import io
import json
import re
import zipfile
import zlib
from uuid import uuid4

import pytest
from pydantic import ValidationError


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decompress ReportLab PDF content streams to inspect rendered text via stdlib."""
    import base64

    chunks = [pdf_bytes.decode("latin-1", errors="ignore")]
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf_bytes, re.DOTALL):
        raw = match.group(1).strip()
        for candidate in (raw,):
            try:
                chunks.append(zlib.decompress(candidate).decode("latin-1", errors="ignore"))
                continue
            except Exception:
                pass
            try:
                a85 = candidate if candidate.endswith(b"~>") else candidate + b"~>"
                if not a85.startswith(b"<~"):
                    a85 = b"<~" + a85
                decoded = base64.a85decode(a85, adobe=True)
                chunks.append(zlib.decompress(decoded).decode("latin-1", errors="ignore"))
            except Exception:
                pass
    return "\n".join(chunks)


def test_provenance_schema_and_validation():
    """I2: Provenance carries mode, provider, model_id, model_hash, canonicalization_version, tool_version."""
    from shared.provenance import Provenance
    from shared.schemas import EvidenceObject, ModuleEvidence

    prov = Provenance(
        mode="heuristic",
        provider="voiceguard.spectral",
        model_id="spectral-flatness-v1",
        model_hash="none",
        canonicalization_version="evidence-v1",
        tool_version="1.0.0",
    )
    assert prov.mode == "heuristic"

    with pytest.raises(ValidationError):
        Provenance(
            mode="fabricated",  # invalid literal
            provider="x",
            model_id="y",
            model_hash="z",
            canonicalization_version="evidence-v1",
            tool_version="1.0.0",
        )

    ev = EvidenceObject(
        case_id=uuid4(),
        module_id="voiceguard",
        verdict="uncertain",
        verdict_code="UNCERTAIN",
        confidence=None,
        confidence_tier="low",
        provenance=prov,
    )
    assert ev.provenance.mode == "heuristic"

    me = ModuleEvidence(
        module_id="voiceguard",
        case_id=ev.case_id,
        verdict="uncertain",
        confidence=0.5,
        provenance=prov,
    )
    assert me.provenance.mode == "heuristic"

    # EvidenceObject without provenance must be rejected
    with pytest.raises(ValidationError):
        EvidenceObject(
            case_id=uuid4(),
            module_id="voiceguard",
            verdict="synthetic",
            verdict_code="SYNTHETIC_TTS",
            confidence=0.9,
            confidence_tier="high",
        )


def test_pdf_and_bundle_display_provenance_mode():
    """I2: PDF export and ZIP bundle manifest both surface provenance.mode."""
    from services.case_engine import pdf_export
    from shared.case_transfer import export_case_package
    from shared.provenance import Provenance

    prov = Provenance(
        mode="simulated",
        provider="chaineye.mock",
        model_id="mock-explorer",
        model_hash="none",
        canonicalization_version="evidence-v1",
        tool_version="1.0.0",
    ).model_dump()

    case_dict = {
        "case_id": str(uuid4()),
        "status": "EVIDENCE_SUBMITTED",
        "complainant_type": "Test",
        "reported_loss": "0",
        "anchor_tx_hashes": [],
        "convergence": {},
    }
    ev_list = [
        {
            "evidence_id": str(uuid4()),
            "module_id": "chaineye",
            "verdict": "Simulated trace",
            "confidence": None,
            "confidence_tier": "low",
            "hash_sha256": "0x" + "a" * 64,
            "chain_anchor": None,
            "ipfs_cid": None,
            "payload": {"simulated": True},
            "provenance": prov,
        }
    ]
    pdf_bytes = pdf_export.generate(case_dict, ev_list, [])
    pdf_text = _extract_pdf_text(pdf_bytes)
    assert "SIMULATED" in pdf_text.upper()

    zbytes = export_case_package(case_dict, ev_list)
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["evidence"][0]["provenance"]["mode"] == "simulated"
