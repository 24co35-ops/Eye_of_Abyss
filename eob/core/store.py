"""Lightweight stdlib SQLite storage backend for offline EOB CLI investigations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from eob.core.canonical import (
    CANONICALIZATION_VERSION,
    canonical_sha256,
    evidence_to_canonical_dict,
)
from eob.core.errors import IntegrityError, NotFoundError, UsageError


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat()


class LocalCaseStore:
    """Synchronous SQLite case & evidence store (stdlib only for sub-100ms cold start)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cli_cases (
                    case_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    complainant_type TEXT NOT NULL,
                    reported_loss TEXT,
                    modules_assigned TEXT NOT NULL,
                    convergence TEXT,
                    anchor_tx_hashes TEXT NOT NULL,
                    audit_log TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cli_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cli_cases(case_id) ON DELETE CASCADE,
                    module_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    submitted_by TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    verdict_code TEXT NOT NULL,
                    confidence REAL,
                    confidence_tier TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    canonicalization_version TEXT NOT NULL,
                    artifacts TEXT NOT NULL,
                    hash_sha256 TEXT NOT NULL,
                    chain_anchor TEXT,
                    ipfs_cid TEXT,
                    UNIQUE(case_id, hash_sha256)
                );
                CREATE INDEX IF NOT EXISTS idx_cli_cases_created ON cli_cases(created_at);
                CREATE INDEX IF NOT EXISTS idx_cli_ev_case ON cli_evidence(case_id);
                """
            )

    @staticmethod
    def _decode_case(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "case_id": row["case_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "created_by": row["created_by"],
            "complainant_type": row["complainant_type"],
            "reported_loss": row["reported_loss"],
            "modules_assigned": json.loads(row["modules_assigned"]),
            "convergence": json.loads(row["convergence"]) if row["convergence"] else None,
            "anchor_tx_hashes": json.loads(row["anchor_tx_hashes"]),
            "audit_log": json.loads(row["audit_log"]),
        }

    @staticmethod
    def _decode_evidence(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "evidence_id": row["evidence_id"],
            "case_id": row["case_id"],
            "module_id": row["module_id"],
            "created_at": row["created_at"],
            "submitted_at": row["submitted_at"],
            "submitted_by": row["submitted_by"],
            "created_by": row["created_by"],
            "verdict": row["verdict"],
            "verdict_code": row["verdict_code"],
            "confidence": row["confidence"],
            "confidence_tier": row["confidence_tier"],
            "payload": json.loads(row["payload"]),
            "provenance": json.loads(row["provenance"]),
            "canonicalization_version": row["canonicalization_version"],
            "artifacts": json.loads(row["artifacts"]),
            "hash_sha256": row["hash_sha256"],
            "chain_anchor": row["chain_anchor"],
            "ipfs_cid": row["ipfs_cid"],
        }

    def create_case(
        self,
        *,
        case_id: str | None = None,
        complainant_type: str = "cli_investigation",
        reported_loss: str | None = None,
        modules_assigned: list[str] | None = None,
        created_by: str = "CLI_INVESTIGATOR",
        status: str = "CREATED",
    ) -> dict[str, Any]:
        self.init_schema()
        cid = case_id or str(uuid4())
        now = _utc_iso()
        mods = modules_assigned or []
        audit = [{"ts": now, "actor": created_by, "action": status}]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cli_cases (
                    case_id, status, created_at, updated_at, created_by,
                    complainant_type, reported_loss, modules_assigned,
                    convergence, anchor_tx_hashes, audit_log
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, '[]', ?)
                """,
                (
                    cid,
                    status,
                    now,
                    now,
                    created_by,
                    complainant_type,
                    reported_loss,
                    json.dumps(mods),
                    json.dumps(audit),
                ),
            )
        return self.get_case(cid)

    def list_cases(self) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        self.init_schema()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cli_cases ORDER BY created_at DESC").fetchall()
            out = []
            for r in rows:
                d = self._decode_case(r)
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM cli_evidence WHERE case_id = ?", (d["case_id"],)
                ).fetchone()[0]
                d["evidence_count"] = cnt
                out.append(d)
            return out

    def get_case(self, case_id: str) -> dict[str, Any]:
        self.init_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cli_cases WHERE case_id = ?", (case_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Case not found: {case_id}")
            ev_rows = conn.execute(
                "SELECT * FROM cli_evidence WHERE case_id = ? ORDER BY created_at ASC", (case_id,)
            ).fetchall()
            d = self._decode_case(row)
            d["evidence"] = [self._decode_evidence(e) for e in ev_rows]
            d["evidence_count"] = len(d["evidence"])
            return d

    def add_evidence(self, case_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
        self.init_schema()
        case = self.get_case(case_id)
        if evidence.get("hash_sha256"):
            source_canon = evidence_to_canonical_dict(evidence, include_custody=True)
            source_hash = canonical_sha256(source_canon)
            if evidence["hash_sha256"] != source_hash:
                raise IntegrityError(
                    f"Evidence hash mismatch on add: supplied {evidence['hash_sha256']} != canonical {source_hash}"
                )
        ev_dict = evidence_to_canonical_dict({**evidence, "case_id": case_id}, include_custody=True)
        ev_dict["hash_sha256"] = canonical_sha256(ev_dict)

        now = _utc_iso()
        mods = list(case["modules_assigned"])
        if ev_dict["module_id"] not in mods:
            mods.append(ev_dict["module_id"])
        new_status = case["status"]
        if new_status == "CREATED" or new_status == "ACTIVE":
            new_status = "EVIDENCE_SUBMITTED"
        audit = list(case["audit_log"])
        audit.append({"ts": now, "actor": ev_dict["submitted_by"], "action": f"ADDED_EVIDENCE:{ev_dict['module_id']}"})

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cli_evidence (
                    evidence_id, case_id, module_id, created_at, submitted_at,
                    submitted_by, created_by, verdict, verdict_code, confidence,
                    confidence_tier, payload, provenance, canonicalization_version,
                    artifacts, hash_sha256, chain_anchor, ipfs_cid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_dict["evidence_id"],
                    case_id,
                    ev_dict["module_id"],
                    ev_dict["created_at"] or now,
                    ev_dict["submitted_at"] or now,
                    ev_dict["submitted_by"],
                    ev_dict["created_by"],
                    ev_dict["verdict"],
                    ev_dict["verdict_code"],
                    ev_dict["confidence"],
                    ev_dict["confidence_tier"],
                    json.dumps(ev_dict["payload"]),
                    json.dumps(ev_dict["provenance"]),
                    ev_dict.get("canonicalization_version", CANONICALIZATION_VERSION),
                    json.dumps(ev_dict["artifacts"]),
                    ev_dict["hash_sha256"],
                    ev_dict.get("chain_anchor"),
                    ev_dict.get("ipfs_cid"),
                ),
            )
            conn.execute(
                "UPDATE cli_cases SET status=?, updated_at=?, modules_assigned=?, audit_log=? WHERE case_id=?",
                (new_status, now, json.dumps(mods), json.dumps(audit), case_id),
            )
        return ev_dict

    def update_case(
        self,
        case_id: str,
        *,
        status: str | None = None,
        convergence: dict[str, Any] | None = None,
        anchor_tx_hashes: list[str] | None = None,
        audit_entry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        case = self.get_case(case_id)
        now = _utc_iso()
        new_status = status if status is not None else case["status"]
        new_conv = json.dumps(convergence) if convergence is not None else (
            json.dumps(case["convergence"]) if case["convergence"] is not None else None
        )
        new_hashes = anchor_tx_hashes if anchor_tx_hashes is not None else case["anchor_tx_hashes"]
        audit = list(case["audit_log"])
        if audit_entry is not None:
            audit.append(audit_entry)
        with self._connect() as conn:
            conn.execute(
                "UPDATE cli_cases SET status=?, updated_at=?, convergence=?, anchor_tx_hashes=?, audit_log=? WHERE case_id=?",
                (new_status, now, new_conv, json.dumps(new_hashes), json.dumps(audit), case_id),
            )
        return self.get_case(case_id)

    def mark_evidence_anchored(self, evidence_id: str, tx_hash: str, ipfs_cid: str | None = None) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE cli_evidence SET chain_anchor=?, ipfs_cid=COALESCE(?, ipfs_cid) WHERE evidence_id=?",
                (tx_hash, ipfs_cid, evidence_id),
            )
            if cur.rowcount == 0:
                raise UsageError(f"Evidence not found when recording anchor: {evidence_id}")
