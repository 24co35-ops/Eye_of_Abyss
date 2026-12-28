"""I4: Evidence payload round-trip integrity across submit -> store -> converge -> PDF -> bundle -> import."""

from __future__ import annotations

import uuid
from fastapi.testclient import TestClient


def test_evidence_payload_survives_full_lifecycle(tmp_path, monkeypatch):
    """I4: Evidence.payload survives submit -> DB -> converge -> PDF -> bundle -> import -> re-verify."""
    import asyncio

    monkeypatch.setenv("EOA_DEV_SQLITE", "1")
    monkeypatch.setenv("ENVIRONMENT", "development")

    from services.case_engine.db import create_tables
    from services.case_engine.main import app
    from shared.auth import Role, create_access_token
    from shared.canonical import canonical_sha256
    from shared.provenance import Provenance

    asyncio.run(create_tables())

    supervisor_tok = create_access_token(str(uuid.uuid4()), Role.SUPERVISOR.value, "sup@test.local")
    headers = {"Authorization": f"Bearer {supervisor_tok}"}

    rich_payload = {
        "wallet_address": "0x71c83638379185a61142b19127765f14f0d6498b",
        "active_hours": [10, 11, 12],
        "nested": {"hops": 2, "markers": ["peel", "cospend"]},
    }
    prov = Provenance(
        mode="live",
        provider="chaineye.etherscan",
        model_id="vasp-registry-v1",
        model_hash="sha256:0000",
        canonicalization_version="evidence-v1",
        tool_version="1.0.0",
    ).model_dump()

    with TestClient(app) as client:
        # 1. Create case
        c_res = client.post(
            "/cases",
            json={"complainant_type": "Payload Roundtrip Test", "modules_assigned": ["chaineye", "shadowtrace"]},
            headers=headers,
        )
        assert c_res.status_code == 201
        case_id = c_res.json()["case_id"]

        # 2. Submit two evidences with payloads
        ev_id = str(uuid.uuid4())
        sub_res = client.post(
            f"/cases/{case_id}/evidence",
            json={
                "module_id": "chaineye",
                "case_id": case_id,
                "evidence_id": ev_id,
                "confidence": 0.8,
                "verdict": "Trace linked",
                "payload": rich_payload,
                "provenance": prov,
                "artifacts": [],
            },
            headers=headers,
        )
        assert sub_res.status_code == 201
        stored_hash = sub_res.json()["hash_sha256"]

        # Second evidence to trigger convergence
        sub_res2 = client.post(
            f"/cases/{case_id}/evidence",
            json={
                "module_id": "shadowtrace",
                "case_id": case_id,
                "evidence_id": str(uuid.uuid4()),
                "confidence": 0.7,
                "verdict": "Style match",
                "payload": {"active_hours": [10, 11, 14]},
                "provenance": prov,
                "artifacts": [],
            },
            headers=headers,
        )
        assert sub_res2.status_code == 201

        # 3. Export PDF (must succeed)
        pdf_res = client.get(f"/cases/{case_id}/export", headers=headers)
        assert pdf_res.status_code == 200
        assert pdf_res.content.startswith(b"%PDF")

        # 4. Export ZIP package and inspect evidence payload
        pkg_res = client.get(f"/cases/{case_id}/package", headers=headers)
        assert pkg_res.status_code == 200
        zip_bytes = pkg_res.content

        from shared.case_transfer import import_case_package
        imported_case, imported_evs, _ = import_case_package(zip_bytes)
        by_id = {e["evidence_id"]: e for e in imported_evs}
        assert ev_id in by_id
        assert by_id[ev_id]["payload"] == rich_payload
        assert by_id[ev_id]["hash_sha256"] == stored_hash
        assert canonical_sha256(by_id[ev_id]) == stored_hash
