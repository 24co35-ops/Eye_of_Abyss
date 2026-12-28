"""Stage 4 resource bounding, ZIP hardening, webhook retry/DLQ, WS caps, and load tests."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import struct
import threading
import time
import tracemalloc
import uuid
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def _make_wav_bytes(duration_sec: float = 1.5, sr: int = 16000) -> bytes:
    n = int(duration_sec * sr)
    samples = struct.pack(f"<{n}h", *([1000] * n))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples)
    return buf.getvalue()


def test_bounded_ttl_store_evicts_by_ttl_entries_and_bytes():
    from shared.bounded_store import BoundedTTLStore

    now = [100.0]
    store = BoundedTTLStore(ttl_seconds=10.0, max_entries=3, max_bytes=100, clock=lambda: now[0])

    store.set("a", "x" * 20)
    store.set("b", "y" * 20)
    store.set("c", "z" * 20)
    store.set("d", "w" * 20)
    # max_entries=3 evicts oldest ("a")
    assert store.get("a") is None
    assert len(store) == 3

    # max_bytes=100 evicts older items when adding large entry
    store.set("huge", "h" * 80)
    assert len(store) <= 2

    # TTL expiry clears everything after 11s
    now[0] += 11.0
    assert len(store) == 0
    assert store.stats()["evictions_ttl"] >= 1


def test_voiceguard_concurrent_50_uploads_bounded_and_returns_429(monkeypatch):
    """50 concurrent uploads: saturated requests return 429 cleanly and memory stays flat after TTL."""
    import services.voiceguard.inference.model as im
    import services.voiceguard.main as vg_main
    from services.voiceguard.inference.model import ECAPAStub
    from shared.auth import Role, create_access_token
    from shared.bounded_store import JobStore

    # Fast TTL & small entry cap to test bounded footprint + saturation 429s
    monkeypatch.setattr(vg_main, "_jobs", JobStore(ttl_seconds=0.2, max_entries=10, max_bytes=512 * 1024))
    monkeypatch.setattr(vg_main, "_USER_MAX_CONCURRENT", 2)
    monkeypatch.setattr(vg_main, "_MAX_QUEUE", 4)
    im._wav2vec_pipeline = None
    im._ecapa_model = ECAPAStub()
    im._ecapa_model.eval()

    wav = _make_wav_bytes(1.5)
    # Use a single user token across 50 concurrent uploads to trigger per-user quota + queue cap (429)
    tok = create_access_token(str(uuid.uuid4()), Role.INVESTIGATOR.value, "load@eob.local")

    # Add tiny deliberate delay inside infer_window so workers genuinely overlap in flight
    orig_infer = vg_main.infer_window

    def _slow_infer(w, model_choice="ensemble"):
        time.sleep(0.05)
        return orig_infer(w, model_choice=model_choice)

    monkeypatch.setattr(vg_main, "infer_window", _slow_infer)

    tracemalloc.start()
    try:
        with patch("services.voiceguard.main.load_models", return_value=None):
            with TestClient(vg_main.app, raise_server_exceptions=False) as client:
                statuses: list[int] = []
                lock = threading.Lock()

                def _upload(_idx: int):
                    resp = client.post(
                        "/analyze/file",
                        files={"file": ("sample.wav", wav, "audio/wav")},
                        headers={"Authorization": f"Bearer {tok}"},
                    )
                    with lock:
                        statuses.append(resp.status_code)

                with ThreadPoolExecutor(max_workers=16) as pool:
                    list(pool.map(_upload, range(50)))

                assert len(statuses) == 50
                assert any(s == 200 for s in statuses), f"Expected at least one 200, got {statuses}"
                assert any(s == 429 for s in statuses), f"Expected 429 saturation responses, got {statuses}"
                # Verify zero retained raw_data in surviving job entries
                for k in vg_main._jobs.keys():
                    entry = vg_main._jobs.get(k) or {}
                    assert "raw_data" not in entry
                    assert "windows" not in entry

                # Wait past TTL=0.2s and confirm purge leaves flat/zero entries
                time.sleep(0.25)
                assert vg_main._jobs.purge_expired() >= 0
                assert len(vg_main._jobs) == 0

                metrics_res = client.get("/metrics")
                assert metrics_res.status_code == 200
                snap = metrics_res.json()
                assert snap["service"] == "voiceguard"
                assert "stores" in snap and "jobs" in snap["stores"]
                assert "X-Request-ID" in metrics_res.headers
    finally:
        tracemalloc.stop()


def test_voiceguard_ws_enforces_byte_cap(monkeypatch):
    """WebSocket /analyze/stream enforces WS_MAX_BYTES and returns error frame."""
    import services.voiceguard.inference.model as im
    import services.voiceguard.main as vg_main
    from services.voiceguard.inference.model import ECAPAStub
    from shared.auth import Role, create_access_token

    monkeypatch.setattr(vg_main, "_WS_MAX_BYTES", 1024)
    im._wav2vec_pipeline = None
    im._ecapa_model = ECAPAStub()
    im._ecapa_model.eval()
    tok = create_access_token(str(uuid.uuid4()), Role.INVESTIGATOR.value, "ws@eob.local")

    with patch("services.voiceguard.main.load_models", return_value=None):
        with TestClient(vg_main.app, raise_server_exceptions=False) as client:
            with client.websocket_connect("/analyze/stream", headers={"Authorization": f"Bearer {tok}"}) as ws:
                ws.send_bytes(b"\x00" * 2048)
                msg = ws.receive_json()
                assert msg.get("error") == "stream_bytes_exceeded"


def test_zip_import_hardening_rejects_traversal_bad_checksum_and_bombs():
    from shared.case_transfer import export_case_package, import_case_package

    # 1. Path traversal rejected
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../evil.txt", b"pwned")
        zf.writestr("manifest.json", b"{}")
        zf.writestr("checksum.sha256", hashlib.sha256(b"{}").hexdigest() + "  manifest.json\n")
    with pytest.raises(ValueError, match="traversal"):
        import_case_package(buf.getvalue())

    # 2. Entry count cap rejected
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        zf.writestr("manifest.json", b"{}")
        zf.writestr("checksum.sha256", hashlib.sha256(b"{}").hexdigest() + "  manifest.json\n")
        for i in range(5):
            zf.writestr(f"artifacts/f{i}.bin", b"a")
    with pytest.raises(ValueError, match="entry count"):
        import_case_package(buf2.getvalue(), max_entries=4)

    # 3. Uncompressed byte cap rejected
    big_pkg = export_case_package({"case_id": str(uuid.uuid4())}, [], {"blob.bin": b"A" * 2000})
    with pytest.raises(ValueError, match="size limit"):
        import_case_package(big_pkg, max_uncompressed_bytes=500)

    # 4. Tampered artifact checksum rejected
    buf4 = io.BytesIO()
    m_bytes = json.dumps({"case": {}, "evidence": []}).encode("utf-8")
    with zipfile.ZipFile(buf4, "w") as zf:
        zf.writestr("manifest.json", m_bytes)
        zf.writestr("checksum.sha256", hashlib.sha256(m_bytes).hexdigest() + "  manifest.json\n")
        zf.writestr("artifacts/photo.jpg", b"REAL_BYTES")
        zf.writestr("artifacts/photo.jpg.sha256", ("0" * 64) + "  photo.jpg\n")
    with pytest.raises(ValueError, match="Integrity check failed"):
        import_case_package(buf4.getvalue())


def test_import_case_endpoint_creates_unverified_draft(monkeypatch):
    """POST /cases/import resets status=CREATED, created_by=importer, anchors unverified."""
    monkeypatch.setenv("EOA_DEV_SQLITE", "1")
    monkeypatch.setenv("ENVIRONMENT", "development")

    from services.case_engine.db import create_tables
    from services.case_engine.main import app
    from shared.auth import Role, create_access_token
    from shared.case_transfer import export_case_package
    from shared.provenance import Provenance

    asyncio.run(create_tables())

    orig_owner = str(uuid.uuid4())
    importer_id = str(uuid.uuid4())
    sup_tok = create_access_token(importer_id, Role.SUPERVISOR.value, "imp@eob.local")

    case_id = str(uuid.uuid4())
    ev_id = str(uuid.uuid4())
    prov = Provenance(
        mode="live",
        provider="chaineye.etherscan",
        model_id="vasp-v1",
        model_hash="sha256:00",
        canonicalization_version="evidence-v1",
        tool_version="1.0",
    ).model_dump()
    zip_bytes = export_case_package(
        {
            "case_id": case_id,
            "status": "ANCHORED",
            "created_by": orig_owner,
            "complainant_type": "Wire Fraud",
            "anchor_tx_hashes": ["0x" + "ab" * 32],
        },
        [
            {
                "evidence_id": ev_id,
                "module_id": "chaineye",
                "submitted_by": orig_owner,
                "created_by": orig_owner,
                "verdict": "Suspicious hop",
                "hash_sha256": hashlib.sha256(ev_id.encode()).hexdigest(),
                "chain_anchor": "0x" + "ab" * 32,
                "payload": {"wallet_address": "0x123"},
                "provenance": prov,
                "canonicalization_version": "evidence-v1",
            }
        ],
    )

    with TestClient(app) as client:
        res = client.post(
            "/cases/import",
            files={"file": ("case.zip", zip_bytes, "application/zip")},
            headers={"Authorization": f"Bearer {sup_tok}"},
        )
        assert res.status_code == 201
        body = res.json()
        assert body["status"] == "CREATED"
        assert body["created_by"] == importer_id
        assert body["anchor_tx_hashes"] == []

        verify_res = client.get(
            f"/cases/{case_id}/evidence/{ev_id}/verify",
            headers={"Authorization": f"Bearer {sup_tok}"},
        )
        assert verify_res.status_code == 200
        assert verify_res.json()["chain_anchor"] is None


def test_webhook_retries_backoff_and_dlq(monkeypatch):
    """Failed webhook deliveries retry N times and move to bounded DLQ."""
    from shared import webhooks

    webhooks._WEBHOOKS.clear()
    webhooks._DLQ.clear()
    monkeypatch.setattr(webhooks, "_get_redis", lambda: None)
    monkeypatch.setattr(webhooks, "assert_public_http_url", lambda url, https_only=False: url)

    calls = [0]

    def _always_fail(url, secret, payload_bytes, event_type):
        calls[0] += 1
        return False, "connection refused"

    monkeypatch.setattr(webhooks, "_send_webhook_sync", _always_fail)
    sub = webhooks.register_webhook("https://example.com/hook", events=["evidence.submitted"])

    delivered = asyncio.run(
        webhooks.dispatch_webhook_event(
            "evidence.submitted",
            {"case_id": "123"},
            attempts=3,
            base_delay=0.01,
        )
    )
    assert delivered == 0
    assert calls[0] == 3
    dlq = webhooks.list_webhook_dlq()
    assert len(dlq) == 1
    assert dlq[0]["subscription_id"] == sub["id"]
    assert dlq[0]["event"] == "evidence.submitted"


def test_celery_webhook_task_retries_backoff_dlq_and_ssrf(monkeypatch):
    """Durable Celery webhook task schedules exponential backoff, records DLQ on exhaustion, and blocks SSRF."""
    from services.case_engine.tasks import deliver_webhook_task
    from shared import webhooks

    webhooks._WEBHOOKS.clear()
    webhooks._DLQ.clear()
    monkeypatch.setattr(webhooks, "_get_redis", lambda: None)
    monkeypatch.setattr(webhooks, "assert_public_http_url", lambda url, https_only=False: url)

    # Production mode without REDIS_URL fails closed on webhook trigger
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        asyncio.run(webhooks.trigger_webhook_event("evidence.submitted", {"case_id": "c1"}))
    monkeypatch.setenv("ENVIRONMENT", "development")

    # 1. Enqueue queues Celery tasks when REDIS_URL is set
    sub = webhooks.register_webhook("https://example.com/hook", events=["evidence.submitted"])
    queued = []
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    cnt = asyncio.run(
        webhooks.trigger_webhook_event(
            "evidence.submitted",
            {"case_id": "c1"},
            enqueue_fn=lambda sid, ev, body: queued.append((sid, ev, body)),
        )
    )
    assert cnt == 1
    assert queued[0][0] == sub["id"]

    # 2. Transient HTTP failure schedules retry with exponential backoff
    monkeypatch.setattr(webhooks, "_send_webhook_sync", lambda *a: (False, "HTTP 502"))
    monkeypatch.setattr(webhooks, "WEBHOOK_RETRY_BASE_SEC", 2.0)

    class _RetryCalled(Exception):
        def __init__(self, countdown):
            self.countdown = countdown

    def _fake_retry(*, exc=None, countdown=None):
        raise _RetryCalled(countdown)

    monkeypatch.setattr(deliver_webhook_task, "retry", _fake_retry)
    deliver_webhook_task.push_request(retries=1)
    try:
        with pytest.raises(_RetryCalled) as rc:
            deliver_webhook_task.run(sub["id"], "evidence.submitted", '{"ok":1}')
        assert rc.value.countdown == 4
    finally:
        deliver_webhook_task.pop_request()

    # 3. Exhausted retries move event to DLQ
    deliver_webhook_task.push_request(retries=deliver_webhook_task.max_retries)
    try:
        res = deliver_webhook_task.run(sub["id"], "evidence.submitted", '{"ok":1}')
        assert res["status"] == "dlq"
        assert res["permanent"] is False
    finally:
        deliver_webhook_task.pop_request()

    # 4. SSRF violation goes straight to DLQ without retry
    webhooks._DLQ.clear()
    monkeypatch.undo()
    sub_ssrf = webhooks.WebhookSubscription(
        id="ssrf12345678",
        url="http://169.254.169.254/latest/meta-data",
        encrypted_secret="sec",
        events=["*"],
    )
    webhooks._WEBHOOKS[sub_ssrf.id] = sub_ssrf
    res_ssrf = deliver_webhook_task.run(sub_ssrf.id, "evidence.submitted", '{"ok":1}')
    assert res_ssrf["status"] == "dlq"
    assert res_ssrf["permanent"] is True
    assert "SSRF_BLOCKED" in res_ssrf["error"]
    assert len(webhooks.list_webhook_dlq()) == 1


def test_all_services_expose_metrics_and_request_id():
    from services.case_engine.main import app as ce_app
    from services.chaineye.main import app as ch_app
    from services.shadowtrace.main import app as st_app
    from services.voiceguard.main import app as vg_app

    for svc_app, expected_name in [
        (ce_app, "case-engine"),
        (vg_app, "voiceguard"),
        (st_app, "shadowtrace"),
        (ch_app, "chaineye"),
    ]:
        with TestClient(svc_app, raise_server_exceptions=False) as client:
            r = client.get("/metrics", headers={"X-Request-ID": "req-trace-123"})
            assert r.status_code == 200
            assert r.headers.get("X-Request-ID") == "req-trace-123"
            assert r.json()["service"] == expected_name

