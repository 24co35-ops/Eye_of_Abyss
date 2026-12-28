"""Unit tests for EOA local-first storage backend (PR 2)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from eoa.core.interfaces import compute_canonical_evidence_hash
from eoa.storage import LocalArtifactStore, SQLStorageBackend, StorageConfig, get_storage_backend
from shared.schemas import EvidenceObject


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect EOA_HOME to a temp dir and unset remote DSNs."""
    monkeypatch.setenv("EOA_HOME", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("EOA_DATABASE_URL", raising=False)
    monkeypatch.delenv("EOA_ARTIFACT_BACKEND", raising=False)
    return tmp_path


@pytest.mark.asyncio
async def test_sqlite_wal_mode_and_lifecycle(isolated_env: Path):
    """Verify default SQLite WAL mode, case creation, listing, and convergence persistence."""
    backend = get_storage_backend()
    try:
        assert backend.config.is_remote_db is False
        assert "sqlite+aiosqlite" in backend.config.database_url
        await backend.init()

        # Verify SQLite WAL pragma
        async with backend.session_factory() as session:
            mode = (await session.execute(text("PRAGMA journal_mode"))).scalar_one()
            assert str(mode).lower() == "wal"

        case = await backend.create_case(
            created_by="ANALYST_1",
            complainant_type="voice_scam",
            reported_loss="25000 USD",
            modules_assigned=["voiceguard", "shadowtrace"],
            mode="local",
        )
        assert case.status == "CREATED"
        assert case.created_by == "ANALYST_1"

        fetched = await backend.get_case(case.case_id)
        assert fetched is not None
        assert fetched.case_id == case.case_id

        listed = await backend.list_cases()
        assert len(listed) == 1
        assert listed[0].case_id == case.case_id

        await backend.save_convergence(
            case.case_id,
            {"timezone_match": 0.9, "activity_overlap": 0.85, "convergence_confidence": 0.875},
        )
        updated = await backend.get_case(case.case_id)
        assert updated is not None
        assert updated.status == "CONVERGENCE_COMPUTED"
        assert updated.convergence is not None
        assert updated.convergence.convergence_confidence == 0.875
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_evidence_idempotency_deduplication(isolated_env: Path):
    """Verify duplicate idempotency keys or hashes return the original row without error."""
    backend = get_storage_backend()
    try:
        case = await backend.create_case(created_by="ANALYST_1")
        from shared.provenance import Provenance

        ev1 = EvidenceObject(
            case_id=case.case_id,
            module_id="shadowtrace",
            verdict="Matched suspect cluster",
            verdict_code="ATTRIBUTED",
            confidence=0.88,
            confidence_tier="high",
            payload={"sample": "escrow pgp key", "index": 1},
            provenance=Provenance(
                mode="heuristic",
                provider="shadowtrace.stylometry",
                model_id="stylometry-knn-v1",
                model_hash="none",
            ),
        )
        ev1.hash_sha256 = compute_canonical_evidence_hash(ev1.model_dump(mode="json"))

        stored1, dedup1 = await backend.submit_evidence(ev1, idempotency_key="sub-key-001")
        assert dedup1 is False
        assert stored1.evidence_id == ev1.evidence_id

        # Retry with same idempotency_key but a fresh UUID object
        ev2 = ev1.model_copy(update={"evidence_id": uuid4()})
        stored2, dedup2 = await backend.submit_evidence(ev2, idempotency_key="sub-key-001")
        assert dedup2 is True
        assert stored2.evidence_id == ev1.evidence_id

        # Retry with different idempotency_key but identical canonical content hash
        stored3, dedup3 = await backend.submit_evidence(ev2, idempotency_key="sub-key-002")
        assert dedup3 is True
        assert stored3.evidence_id == ev1.evidence_id

        case_after = await backend.get_case(case.case_id)
        assert case_after is not None
        assert len(case_after.evidence) == 1

        audit = await backend.get_audit_log(case.case_id)
        assert [a["action"] for a in audit] == ["CASE_CREATED", "EVIDENCE_SUBMITTED"]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_submit_evidence_missing_case_rolls_back(isolated_env: Path):
    """Verify strict atomic behavior when auto_create_case is False."""
    backend = get_storage_backend()
    try:
        from shared.provenance import Provenance

        ev = EvidenceObject(
            case_id=uuid4(),
            module_id="chaineye",
            verdict="VASP trace",
            verdict_code="VASP_ATTRIBUTED",
            confidence=0.79,
            confidence_tier="high",
            payload={"wallet": "0x123"},
            provenance=Provenance(
                mode="heuristic",
                provider="chaineye.ethereum",
                model_id="vasp-registry-heuristic",
                model_hash="none",
            ),
        )
        with pytest.raises(ValueError, match="does not exist"):
            await backend.submit_evidence(ev, auto_create_case=False)

        assert await backend.list_cases() == []
    finally:
        await backend.close()


def test_local_artifact_store_integrity_and_validation(tmp_path: Path):
    """Verify artifact store SHA-256 verification and malicious payload rejection."""
    store = LocalArtifactStore(tmp_path / "artifacts")
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"synthetic-spectrogram-data"
    expected_sha = hashlib.sha256(png_bytes).hexdigest()

    saved = store.save_bytes("case-123", "spec.png", png_bytes, content_type="image/png")
    assert saved.sha256 == expected_sha
    assert saved.storage_uri.startswith("file://")

    loaded = store.read_bytes(saved.storage_uri, expected_sha256=expected_sha)
    assert loaded == png_bytes

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        store.read_bytes(saved.storage_uri, expected_sha256="0" * 64)

    with pytest.raises(ValueError, match="prohibited"):
        store.save_bytes("case-123", "evil.ps1", b"echo pwned")


def test_config_upgrades_on_postgres_dsn(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify remote DSN auto-upgrades StorageConfig while keeping local default otherwise."""
    local_cfg = StorageConfig.resolve()
    assert local_cfg.is_remote_db is False
    assert "sqlite+aiosqlite" in local_cfg.database_url

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:strongpassword1234@db.internal:5432/eob")
    remote_cfg = StorageConfig.resolve()
    assert remote_cfg.is_remote_db is True
    assert remote_cfg.database_url.startswith("postgresql+asyncpg://")

