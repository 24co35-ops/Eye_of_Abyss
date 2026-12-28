"""Local-first storage backend with atomic transactions and idempotent evidence writes."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from eoa.core.interfaces import compute_canonical_evidence_hash
from eoa.storage.artifacts import ArtifactStore, LocalArtifactStore, S3ArtifactStore
from eoa.storage.config import StorageConfig
from eoa.storage.models import (
    EOAAnchorRecord,
    EOAAuditLog,
    EOABase,
    EOACase,
    EOAEvidence,
    utc_now,
)
from shared.schemas import Artifact, CaseFile, CrossModuleSignals, EvidenceObject

logger = logging.getLogger("eoa.storage")


def _parse_uuid(val: str | UUID) -> UUID:
    return val if isinstance(val, UUID) else UUID(str(val))


def _row_to_case_file(row: EOACase, evidence_rows: list[EOAEvidence] | None = None) -> CaseFile:
    ev_objs = [_row_to_evidence(e) for e in (evidence_rows or [])]
    conv = CrossModuleSignals(**row.convergence) if row.convergence else None
    return CaseFile(
        case_id=row.case_id,
        status=row.status,  # type: ignore[arg-type]
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        complainant_type=row.complainant_type,
        reported_loss=row.reported_loss,
        modules_assigned=list(row.modules_assigned or []),
        evidence=ev_objs,
        convergence=conv,
        anchor_tx_hashes=list(row.anchor_tx_hashes or []),
    )


def _row_to_evidence(row: EOAEvidence) -> EvidenceObject:
    from shared.provenance import Provenance

    artifacts = [Artifact(**a) if isinstance(a, dict) else a for a in (row.artifacts or [])]
    payload_dict = dict(row.payload or {})
    raw_prov = payload_dict.get("_provenance")
    prov = (
        Provenance(**raw_prov)
        if isinstance(raw_prov, dict)
        else Provenance(
            mode="heuristic",
            provider=f"eoa.{row.module_id}",
            model_id="local-store",
            model_hash="none",
        )
    )
    return EvidenceObject(
        evidence_id=row.evidence_id,
        case_id=row.case_id,
        module_id=row.module_id,
        created_at=row.created_at,
        created_by=row.created_by,
        verdict=row.verdict,
        verdict_code=row.verdict_code,
        confidence=row.confidence,
        confidence_tier=row.confidence_tier,  # type: ignore[arg-type]
        payload=payload_dict,
        provenance=prov,
        artifacts=artifacts,
        submitted_by=row.submitted_by,
        submitted_at=row.submitted_at,
        hash_sha256=row.hash_sha256,
        chain_anchor=row.chain_anchor,
        ipfs_cid=row.ipfs_cid,
    )


class StorageBackend(ABC):
    """Abstract storage contract implemented by local SQLite and upgraded Postgres backends."""

    @property
    @abstractmethod
    def artifacts(self) -> ArtifactStore:
        """Artifact store associated with this backend."""

    @abstractmethod
    async def init(self) -> None:
        """Initialize schema / tables."""

    @abstractmethod
    async def create_case(
        self,
        case_id: Optional[UUID] = None,
        created_by: str = "OFFICER_CLI",
        complainant_type: str = "cli_investigation",
        reported_loss: Optional[str] = None,
        modules_assigned: Optional[list[str]] = None,
        mode: str = "local",
    ) -> CaseFile:
        """Create and persist a new CaseFile atomically."""

    @abstractmethod
    async def get_case(self, case_id: str | UUID) -> Optional[CaseFile]:
        """Fetch a CaseFile including its persisted EvidenceObjects."""

    @abstractmethod
    async def list_cases(self, limit: int = 50, offset: int = 0) -> list[CaseFile]:
        """List cases ordered by newest updated_at first."""

    @abstractmethod
    async def submit_evidence(
        self,
        evidence: EvidenceObject,
        idempotency_key: Optional[str] = None,
        auto_create_case: bool = True,
        mode: str = "local",
    ) -> tuple[EvidenceObject, bool]:
        """Atomically persist evidence with idempotency deduplication.

        Returns `(persisted_evidence, deduplicated)`.
        """

    @abstractmethod
    async def save_convergence(self, case_id: str | UUID, signals: dict[str, Any]) -> None:
        """Persist cross-module convergence signals and advance status when applicable."""

    @abstractmethod
    async def get_audit_log(self, case_id: str | UUID) -> list[dict[str, Any]]:
        """Return ordered audit entries for a case."""

    @abstractmethod
    async def close(self) -> None:
        """Dispose connection pools."""


class SQLStorageBackend(StorageBackend):
    """Local-first SQLite WAL backend that upgrades seamlessly to PostgreSQL."""

    def __init__(self, config: Optional[StorageConfig] = None):
        self.config = config or StorageConfig.resolve()
        self.is_sqlite = "sqlite" in self.config.database_url
        connect_args = {"timeout": 60} if self.is_sqlite else {}
        self.engine: AsyncEngine = create_async_engine(
            self.config.database_url,
            echo=False,
            pool_pre_ping=True,
            connect_args=connect_args,
        )
        if self.is_sqlite:
            @event.listens_for(self.engine.sync_engine, "connect")
            def _configure_sqlite(dbapi_conn, _record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=60000")
                cursor.close()

        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._artifact_store: ArtifactStore = (
            S3ArtifactStore()
            if self.config.is_remote_artifacts
            else LocalArtifactStore(self.config.artifacts_dir)
        )
        self._initialized = False

    @property
    def artifacts(self) -> ArtifactStore:
        return self._artifact_store

    async def init(self) -> None:
        if self._initialized:
            return
        async with self.engine.begin() as conn:
            await conn.run_sync(EOABase.metadata.create_all)
        self._initialized = True

    async def create_case(
        self,
        case_id: Optional[UUID] = None,
        created_by: str = "OFFICER_CLI",
        complainant_type: str = "cli_investigation",
        reported_loss: Optional[str] = None,
        modules_assigned: Optional[list[str]] = None,
        mode: str = "local",
    ) -> CaseFile:
        await self.init()
        cid = case_id or uuid4()
        now = utc_now()
        modules = list(modules_assigned or [])

        async with self.session_factory() as session:
            async with session.begin():
                case_row = EOACase(
                    case_id=cid,
                    status="CREATED",
                    created_at=now,
                    updated_at=now,
                    created_by=created_by,
                    complainant_type=complainant_type,
                    reported_loss=reported_loss,
                    mode=mode,
                    modules_assigned=modules,
                    anchor_tx_hashes=[],
                    audit_log=[
                        {"ts": now.isoformat(), "actor": created_by, "action": f"CASE_CREATED ({mode})"}
                    ],
                )
                session.add(case_row)
                await session.flush()
                session.add(
                    EOAAuditLog(
                        case_id=cid,
                        actor=created_by,
                        action="CASE_CREATED",
                        detail={"mode": mode, "modules_assigned": modules},
                        timestamp=now,
                    )
                )
            await session.refresh(case_row)
            return _row_to_case_file(case_row, [])

    async def get_case(self, case_id: str | UUID) -> Optional[CaseFile]:
        await self.init()
        cid = _parse_uuid(case_id)
        async with self.session_factory() as session:
            case_row = (
                await session.execute(select(EOACase).where(EOACase.case_id == cid))
            ).scalar_one_or_none()
            if not case_row:
                return None
            ev_rows = (
                await session.execute(
                    select(EOAEvidence)
                    .where(EOAEvidence.case_id == cid)
                    .order_by(EOAEvidence.submitted_at.asc())
                )
            ).scalars().all()
            return _row_to_case_file(case_row, list(ev_rows))

    async def list_cases(self, limit: int = 50, offset: int = 0) -> list[CaseFile]:
        await self.init()
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(EOACase)
                    .order_by(EOACase.updated_at.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).scalars().all()
            result: list[CaseFile] = []
            for row in rows:
                ev_rows = (
                    await session.execute(
                        select(EOAEvidence).where(EOAEvidence.case_id == row.case_id)
                    )
                ).scalars().all()
                result.append(_row_to_case_file(row, list(ev_rows)))
            return result

    async def submit_evidence(
        self,
        evidence: EvidenceObject,
        idempotency_key: Optional[str] = None,
        auto_create_case: bool = True,
        mode: str = "local",
    ) -> tuple[EvidenceObject, bool]:
        await self.init()

        ev_copy = evidence.model_copy(deep=True)
        cid = ev_copy.case_id or uuid4()
        ev_copy.case_id = cid

        if not ev_copy.hash_sha256:
            ev_copy.hash_sha256 = compute_canonical_evidence_hash(ev_copy.model_dump(mode="json"))

        effective_idem = (idempotency_key or "").strip() or None
        now = utc_now()

        async with self.session_factory() as session:
            async with session.begin():
                # 1. Idempotency check by key or canonical evidence hash
                if effective_idem:
                    existing_by_key = (
                        await session.execute(
                            select(EOAEvidence).where(EOAEvidence.idempotency_key == effective_idem)
                        )
                    ).scalar_one_or_none()
                    if existing_by_key:
                        return _row_to_evidence(existing_by_key), True

                existing_by_hash = (
                    await session.execute(
                        select(EOAEvidence).where(EOAEvidence.hash_sha256 == ev_copy.hash_sha256)
                    )
                ).scalar_one_or_none()
                if existing_by_hash:
                    return _row_to_evidence(existing_by_hash), True

                # 2. Ensure parent Case exists inside the same atomic transaction
                case_row = (
                    await session.execute(select(EOACase).where(EOACase.case_id == cid))
                ).scalar_one_or_none()

                if case_row is None:
                    if not auto_create_case:
                        raise ValueError(f"Case {cid} does not exist")
                    case_row = EOACase(
                        case_id=cid,
                        status="ACTIVE",
                        created_at=now,
                        updated_at=now,
                        created_by=ev_copy.created_by,
                        complainant_type="cli_investigation",
                        mode=mode,
                        modules_assigned=[ev_copy.module_id],
                        anchor_tx_hashes=[],
                        audit_log=[
                            {
                                "ts": now.isoformat(),
                                "actor": ev_copy.created_by,
                                "action": f"CASE_CREATED ({mode})",
                            }
                        ],
                    )
                    session.add(case_row)
                    await session.flush()

                # 3. Persist immutable Evidence row
                ev_row = EOAEvidence(
                    evidence_id=ev_copy.evidence_id,
                    case_id=cid,
                    module_id=ev_copy.module_id,
                    idempotency_key=effective_idem,
                    created_at=ev_copy.created_at,
                    submitted_at=ev_copy.submitted_at,
                    submitted_by=ev_copy.submitted_by,
                    created_by=ev_copy.created_by,
                    verdict=ev_copy.verdict,
                    verdict_code=ev_copy.verdict_code,
                    confidence=float(ev_copy.confidence) if ev_copy.confidence is not None else None,
                    confidence_tier=ev_copy.confidence_tier,
                    payload=ev_copy.payload or {},
                    artifacts=[a.model_dump(mode="json") for a in ev_copy.artifacts],
                    hash_sha256=ev_copy.hash_sha256,
                    chain_anchor=ev_copy.chain_anchor,
                    ipfs_cid=ev_copy.ipfs_cid,
                )
                session.add(ev_row)

                # 4. Update Case modules, status, and audit trail atomically
                assigned = list(case_row.modules_assigned or [])
                if ev_copy.module_id not in assigned:
                    assigned.append(ev_copy.module_id)
                case_row.modules_assigned = assigned
                if case_row.status == "CREATED":
                    case_row.status = "ACTIVE"
                elif case_row.status == "ACTIVE":
                    case_row.status = "EVIDENCE_SUBMITTED"
                case_row.updated_at = now

                audit_entries = list(case_row.audit_log or [])
                audit_entries.append(
                    {
                        "ts": now.isoformat(),
                        "actor": ev_copy.submitted_by,
                        "action": f"EVIDENCE_SUBMITTED module={ev_copy.module_id}",
                    }
                )
                case_row.audit_log = audit_entries

                session.add(
                    EOAAuditLog(
                        case_id=cid,
                        actor=ev_copy.submitted_by,
                        action="EVIDENCE_SUBMITTED",
                        detail={
                            "module_id": ev_copy.module_id,
                            "evidence_id": str(ev_copy.evidence_id),
                            "hash_sha256": ev_copy.hash_sha256,
                            "idempotency_key": effective_idem,
                        },
                        timestamp=now,
                    )
                )

            return ev_copy, False

    async def save_convergence(self, case_id: str | UUID, signals: dict[str, Any]) -> None:
        await self.init()
        cid = _parse_uuid(case_id)
        now = utc_now()
        async with self.session_factory() as session:
            async with session.begin():
                case_row = (
                    await session.execute(select(EOACase).where(EOACase.case_id == cid))
                ).scalar_one_or_none()
                if not case_row:
                    raise ValueError(f"Case {cid} not found")
                case_row.convergence = signals
                if case_row.status in ("CREATED", "ACTIVE", "EVIDENCE_SUBMITTED"):
                    case_row.status = "CONVERGENCE_COMPUTED"
                case_row.updated_at = now
                audit_entries = list(case_row.audit_log or [])
                audit_entries.append(
                    {
                        "ts": now.isoformat(),
                        "actor": "SYSTEM",
                        "action": f"CONVERGENCE_COMPUTED score={signals.get('convergence_confidence')}",
                    }
                )
                case_row.audit_log = audit_entries
                session.add(
                    EOAAuditLog(
                        case_id=cid,
                        actor="SYSTEM",
                        action="CONVERGENCE_COMPUTED",
                        detail=signals,
                        timestamp=now,
                    )
                )

    async def get_audit_log(self, case_id: str | UUID) -> list[dict[str, Any]]:
        await self.init()
        cid = _parse_uuid(case_id)
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(EOAAuditLog)
                    .where(EOAAuditLog.case_id == cid)
                    .order_by(EOAAuditLog.timestamp.asc())
                )
            ).scalars().all()
            return [
                {
                    "log_id": str(r.log_id),
                    "case_id": str(r.case_id) if r.case_id else None,
                    "actor": r.actor,
                    "action": r.action,
                    "detail": r.detail or {},
                    "timestamp": r.timestamp.isoformat() if r.timestamp else None,
                }
                for r in rows
            ]

    async def update_evidence_anchor(
        self,
        evidence_id: str | UUID,
        tx_hash: str,
        ipfs_cid: Optional[str] = None,
    ) -> None:
        """Atomically record confirmed on-chain anchor on Evidence + Case."""
        await self.init()
        eid = _parse_uuid(evidence_id)
        now = utc_now()
        async with self.session_factory() as session:
            async with session.begin():
                ev_row = (
                    await session.execute(select(EOAEvidence).where(EOAEvidence.evidence_id == eid))
                ).scalar_one_or_none()
                if not ev_row:
                    return
                ev_row.chain_anchor = tx_hash
                if ipfs_cid:
                    ev_row.ipfs_cid = ipfs_cid

                case_row = (
                    await session.execute(select(EOACase).where(EOACase.case_id == ev_row.case_id))
                ).scalar_one_or_none()
                if case_row:
                    hashes = list(case_row.anchor_tx_hashes or [])
                    if tx_hash and tx_hash not in hashes:
                        hashes.append(tx_hash)
                    case_row.anchor_tx_hashes = hashes
                    case_row.status = "ANCHORED"
                    case_row.updated_at = now
                    session.add(
                        EOAAuditLog(
                            case_id=case_row.case_id,
                            actor="ANCHOR_RELAYER",
                            action="EVIDENCE_ANCHORED",
                            detail={"evidence_id": str(eid), "tx_hash": tx_hash, "ipfs_cid": ipfs_cid},
                            timestamp=now,
                        )
                    )

    async def close(self) -> None:
        await self.engine.dispose()


def get_storage_backend(
    db_url: Optional[str] = None,
    artifacts_dir: Optional[str] = None,
) -> SQLStorageBackend:
    """Factory returning a configured local-first or upgraded remote StorageBackend."""
    from pathlib import Path

    art_path = Path(artifacts_dir) if artifacts_dir else None
    cfg = StorageConfig.resolve(db_url=db_url, artifacts_dir=art_path)
    return SQLStorageBackend(cfg)
