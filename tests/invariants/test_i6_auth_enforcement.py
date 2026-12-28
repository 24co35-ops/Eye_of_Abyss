"""I6: Auth everywhere — mutating routes require rank >= INVESTIGATOR, VIEWER read-only, WS requires token."""

from __future__ import annotations

from uuid import uuid4
import pytest
from fastapi.testclient import TestClient


def _tokens():
    from shared.auth import Role, create_access_token

    return (
        create_access_token(str(uuid4()), Role.VIEWER.value, "viewer@test.local"),
        create_access_token(str(uuid4()), Role.INVESTIGATOR.value, "inv@test.local"),
    )


def test_voiceguard_auth_and_ws():
    from services.voiceguard.main import app

    viewer_tok, _ = _tokens()
    with TestClient(app) as client:
        assert client.post("/analyze/file", files={"file": ("a.wav", b"RIFF", "audio/wav")}).status_code == 401
        assert (
            client.post(
                "/analyze/file",
                files={"file": ("a.wav", b"RIFF", "audio/wav")},
                headers={"Authorization": f"Bearer {viewer_tok}"},
            ).status_code
            == 403
        )
        assert client.get(f"/analysis/{uuid4()}").status_code == 401

        # WebSocket without token must be rejected before accept
        with pytest.raises(Exception):
            with client.websocket_connect("/analyze/stream"):
                pass

        # WebSocket with VIEWER token must be rejected
        with pytest.raises(Exception):
            with client.websocket_connect(f"/analyze/stream?token={viewer_tok}"):
                pass


def test_shadowtrace_auth():
    from services.shadowtrace.main import app

    viewer_tok, _ = _tokens()
    with TestClient(app) as client:
        for method, path, body in [
            ("post", "/fingerprint", {"text": "hello world"}),
            ("post", "/attribute", {"text": "hello world"}),
            ("post", "/actors", {"handles": ["test"]}),
        ]:
            assert getattr(client, method)(path, json=body).status_code == 401
            assert (
                getattr(client, method)(
                    path, json=body, headers={"Authorization": f"Bearer {viewer_tok}"}
                ).status_code
                == 403
            )
        assert client.get(f"/actors/{uuid4()}").status_code == 401


def test_chaineye_auth():
    from services.chaineye.main import app

    viewer_tok, _ = _tokens()
    with TestClient(app) as client:
        assert client.post("/trace/wallet", json={"wallet_address": "0x" + "1" * 40}).status_code == 401
        assert (
            client.post(
                "/trace/wallet",
                json={"wallet_address": "0x" + "1" * 40},
                headers={"Authorization": f"Bearer {viewer_tok}"},
            ).status_code
            == 403
        )
        assert client.get(f"/trace/{uuid4()}").status_code == 401


def test_case_engine_viewer_readonly():
    import asyncio
    from services.case_engine.db import create_tables
    from services.case_engine.main import app

    asyncio.run(create_tables())
    viewer_tok, _ = _tokens()
    with TestClient(app) as client:
        assert client.post("/cases", json={"complainant_type": "Fraud"}).status_code == 401
        assert (
            client.post(
                "/cases",
                json={"complainant_type": "Fraud"},
                headers={"Authorization": f"Bearer {viewer_tok}"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/cases/{uuid4()}/evidence",
                json={"module_id": "vg", "case_id": str(uuid4()), "confidence": 0.5, "verdict": "x"},
                headers={"Authorization": f"Bearer {viewer_tok}"},
            ).status_code
            == 403
        )

