"""I3: Canonical SHA-256 — one function computes identical hashes across store, anchor, manifest."""

from __future__ import annotations

import io
import json
import zipfile
from uuid import uuid4


def test_single_canonical_hash_across_consumers():
    """I3: sha256(stored) == sha256(anchored payload) == sha256(manifest) via shared.canonical."""
    from shared.canonical import CANONICALIZATION_VERSION, canonical_sha256
    from shared.provenance import Provenance
    from shared.schemas import EvidenceObject
    from shared.case_transfer import export_case_package
    from services.case_engine.anchoring.anchor import compute_evidence_hash

    assert CANONICALIZATION_VERSION == "evidence-v1"

    ev = EvidenceObject(
        case_id=uuid4(),
        module_id="shadowtrace",
        verdict="unattributed",
        verdict_code="UNATTRIBUTED",
        confidence=None,
        confidence_tier="low",
        payload={"nested": {"b": 2, "a": 1}, "text_sample": "hello"},
        provenance=Provenance(
            mode="heuristic",
            provider="shadowtrace.stylometry",
            model_id="stylometry-v1",
            model_hash="none",
            canonicalization_version=CANONICALIZATION_VERSION,
            tool_version="1.0.0",
        ),
    )

    h1 = canonical_sha256(ev)
    # Anchoring compute_evidence_hash must agree with canonical_sha256 (0x-prefixed 64 hex)
    h2_hex, _ = compute_evidence_hash(ev)
    assert h1 == h2_hex
    assert h1.startswith("0x") and len(h1) == 66

    # Reordered dict keys yield exact same hash
    ev_dict = ev.model_dump(mode="json")
    reordered = dict(reversed(list(ev_dict.items())))
    assert canonical_sha256(reordered) == h1

    # Bundle manifest preserves exact evidence hash
    ev_dict["hash_sha256"] = h1
    zbytes = export_case_package({"case_id": str(ev.case_id), "status": "CREATED"}, [ev_dict])
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        manifest = json.loads(zf.read("manifest.json"))
        manifest_ev = manifest["evidence"][0]
        assert manifest_ev["hash_sha256"] == h1
        assert canonical_sha256(manifest_ev) == h1

