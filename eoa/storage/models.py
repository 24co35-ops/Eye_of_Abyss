"""SQLAlchemy async ORM models for EOA standalone and upgraded backends.

Compatible with both SQLite (WAL mode) and PostgreSQL.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class EOABase(DeclarativeBase):
    """Declarative base for standalone EOA persistence."""


class EOACase(EOABase):
    """Investigation case header and lifecycle metadata."""

    __tablename__ = "eoa_cases"

    case_id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    status = Column(String(40), nullable=False, default="CREATED")
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
    created_by = Column(String(120), nullable=False, default="OFFICER_CLI")
    complainant_type = Column(String(120), nullable=False, default="cli_investigation")
    reported_loss = Column(String(80), nullable=True)
    mode = Column(String(20), nullable=False, default="local")  # local | anchored
    modules_assigned = Column(JSON, nullable=False, default=list)
    convergence = Column(JSON, nullable=True)
    anchor_tx_hashes = Column(JSON, nullable=False, default=list)
    audit_log = Column(JSON, nullable=False, default=list)


class EOAEvidence(EOABase):
    """Immutable forensic EvidenceObject persisted with idempotency guarantees."""

    __tablename__ = "eoa_evidence"

    evidence_id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    case_id = Column(Uuid(as_uuid=True), ForeignKey("eoa_cases.case_id", ondelete="CASCADE"), nullable=False, index=True)
    module_id = Column(String(40), nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=True, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    submitted_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    submitted_by = Column(String(120), nullable=False, default="OFFICER_CLI")
    created_by = Column(String(120), nullable=False, default="OFFICER_CLI")
    verdict = Column(Text, nullable=False)
    verdict_code = Column(String(60), nullable=False)
    confidence = Column(Float, nullable=False)
    confidence_tier = Column(String(10), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    artifacts = Column(JSON, nullable=False, default=list)
    hash_sha256 = Column(String(66), nullable=False, unique=True, index=True)
    chain_anchor = Column(String(90), nullable=True)
    ipfs_cid = Column(String(90), nullable=True)


class EOAAuditLog(EOABase):
    """Append-only structured audit ledger for case actions."""

    __tablename__ = "eoa_audit_log"

    log_id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    case_id = Column(Uuid(as_uuid=True), ForeignKey("eoa_cases.case_id", ondelete="CASCADE"), nullable=True, index=True)
    actor = Column(String(255), nullable=False)
    action = Column(String(120), nullable=False)
    detail = Column(JSON, nullable=False, default=dict)
    timestamp = Column(DateTime(timezone=True), default=utc_now, nullable=False)


class EOAAnchorRecord(EOABase):
    """Idempotent anchoring ledger tracking EVM tx submission & retry state."""

    __tablename__ = "eoa_anchor_records"

    idempotency_key = Column(String(128), primary_key=True)
    evidence_id = Column(Uuid(as_uuid=True), nullable=True, index=True)
    case_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    module_id = Column(String(40), nullable=False)
    evidence_hash = Column(String(66), nullable=False, unique=True, index=True)
    network = Column(String(32), nullable=False, default="polygon")
    ipfs_cid = Column(String(90), nullable=True)
    tx_hash = Column(String(90), nullable=True)
    nonce = Column(Integer, nullable=True)
    status = Column(String(24), nullable=False, default="PENDING", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
