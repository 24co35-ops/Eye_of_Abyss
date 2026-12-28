"""Celery tasks for async anchoring, convergence, and PDF export."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC

from celery import Celery

logger    = logging.getLogger("case_engine.tasks")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")

celery_app = Celery("case_engine", broker=REDIS_URL, backend=REDIS_URL)
celery_app.conf.task_serializer = "json"


# ── Anchor evidence ───────────────────────────────────────────────────────────

@celery_app.task(name="tasks.anchor_evidence")
def anchor_evidence_task(evidence_id: str, case_id: str, evidence_data: dict | None = None):
    """Fetch real Evidence row, pin to IPFS via Pinata, anchor on Polygon, and write tx/cid back."""
    import uuid as _uuid
    from datetime import datetime

    from sqlalchemy import select

    from services.case_engine.anchoring.anchor import anchor_evidence
    from services.case_engine.db import AuditLog, Case, Evidence, SessionLocal
    from shared.canonical import evidence_to_canonical_dict

    async def _load_and_anchor():
        async with SessionLocal() as db:
            ev = (await db.execute(
                select(Evidence).where(Evidence.evidence_id == _uuid.UUID(evidence_id))
            )).scalar_one_or_none()
            if ev is None:
                raise ValueError(f"Evidence {evidence_id} not found for case {case_id}")
            payload = evidence_data if evidence_data is not None else evidence_to_canonical_dict(ev)

        result = await anchor_evidence(payload)
        tx_hash = result.get("tx_hash")
        ipfs_cid = result.get("ipfs_cid")
        if not tx_hash:
            raise RuntimeError("Anchoring returned empty tx_hash")

        async with SessionLocal() as db:
            ev = (await db.execute(
                select(Evidence).where(Evidence.evidence_id == _uuid.UUID(evidence_id))
            )).scalar_one_or_none()
            if ev:
                ev.chain_anchor = tx_hash
                ev.ipfs_cid = ipfs_cid
                case = (await db.execute(select(Case).where(Case.case_id == ev.case_id))).scalar_one_or_none()
                if case:
                    all_ev = (await db.execute(select(Evidence).where(Evidence.case_id == case.case_id))).scalars().all()
                    if all(e.chain_anchor for e in all_ev):
                        case.status = "ANCHORED"
                    hashes = list(case.anchor_tx_hashes or [])
                    if tx_hash not in hashes:
                        hashes.append(tx_hash)
                    case.anchor_tx_hashes = hashes
                    log = list(case.audit_log or [])
                    log.append({"ts": datetime.now(UTC).isoformat(), "actor": "system", "action": f"ANCHORED tx={tx_hash}"})
                    case.audit_log = log
                    db.add(AuditLog(case_id=case.case_id, actor="system", action="ANCHORED", detail={"evidence_id": evidence_id, "tx_hash": tx_hash}))
                await db.commit()
        from shared.webhooks import trigger_webhook_event
        await trigger_webhook_event(
            "case.anchored",
            {
                "case_id": case_id,
                "evidence_id": evidence_id,
                "tx_hash": tx_hash,
                "ipfs_cid": ipfs_cid,
            },
        )
        return result

    async def _record_anchor_failure(err_msg: str):
        async with SessionLocal() as db:
            case = (await db.execute(
                select(Case).where(Case.case_id == _uuid.UUID(case_id))
            )).scalar_one_or_none()
            if case:
                case.status = "READY_TO_ANCHOR"
                log = list(case.audit_log or [])
                log.append({"ts": datetime.now(UTC).isoformat(), "actor": "system", "action": f"ANCHOR_FAILED: {err_msg}"})
                case.audit_log = log
                db.add(AuditLog(case_id=case.case_id, actor="system", action="ANCHOR_FAILED", detail={"evidence_id": evidence_id, "error": err_msg}))
                await db.commit()

    try:
        result = asyncio.run(_load_and_anchor())
        logger.info("Anchored evidence %s: tx=%s cid=%s", evidence_id, result.get("tx_hash"), result.get("ipfs_cid"))
        return result
    except Exception as exc:
        logger.error("anchor_evidence_task failed for %s: %s", evidence_id, exc)
        try:
            asyncio.run(_record_anchor_failure(str(exc)))
        except Exception as audit_exc:
            logger.error("Failed to persist ANCHOR_FAILED audit for %s: %s", case_id, audit_exc)
        return {"status": "error", "error": str(exc), "evidence_id": evidence_id, "case_id": case_id}


# ── Compute convergence ───────────────────────────────────────────────────────

@celery_app.task(name="tasks.compute_convergence")
def compute_convergence_task(case_id: str):
    """Compute CrossModuleSignals and write to cases.convergence."""
    from services.case_engine.convergence import compute_and_save
    try:
        signals = asyncio.run(compute_and_save(case_id))
        logger.info("Convergence for case %s: %s", case_id, signals)
        return {"status": "ok", "case_id": case_id, "signals": signals}
    except Exception as exc:
        logger.error("compute_convergence_task failed for %s: %s", case_id, exc)
        return {"error": str(exc), "case_id": case_id}


# ── Durable webhook delivery ──────────────────────────────────────────────────

@celery_app.task(
    bind=True,
    name="tasks.deliver_webhook",
    max_retries=int(os.getenv("WEBHOOK_RETRY_ATTEMPTS", "3")),
)
def deliver_webhook_task(
    self,
    subscription_id: str,
    event_type: str,
    payload_json: str,
):
    """Deliver signed webhook in Celery with exponential backoff, SSRF check, and DLQ."""
    from shared.webhooks import (
        WEBHOOK_RETRY_BASE_SEC,
        deliver_single_webhook,
        record_webhook_dlq,
    )

    payload_bytes = payload_json.encode("utf-8")
    delivered, permanent, url, err = deliver_single_webhook(
        subscription_id, event_type, payload_bytes
    )
    if delivered:
        return {"status": "delivered", "subscription_id": subscription_id, "event": event_type}

    if permanent or self.request.retries >= self.max_retries:
        record_webhook_dlq(subscription_id, url, event_type, payload_bytes, err or "delivery failed")
        return {
            "status": "dlq",
            "permanent": permanent,
            "subscription_id": subscription_id,
            "event": event_type,
            "error": err,
        }

    countdown = max(1, int(max(1.0, WEBHOOK_RETRY_BASE_SEC) * (2 ** self.request.retries)))
    raise self.retry(exc=RuntimeError(err or "webhook delivery failed"), countdown=countdown)


# ── Generate PDF ──────────────────────────────────────────────────────────────

@celery_app.task(name="tasks.generate_pdf")
def generate_pdf_task(case_id: str):
    """Generate PDF, upload to MinIO, return presigned URL."""
    try:
        url = asyncio.run(_generate_and_upload(case_id))
        return {"status": "ok", "case_id": case_id, "url": url}
    except Exception as exc:
        logger.error("generate_pdf_task failed for %s: %s", case_id, exc)
        return {"error": str(exc), "case_id": case_id}


async def _generate_and_upload(case_id: str) -> str:
    import uuid as _uuid

    from sqlalchemy import select

    from services.case_engine import pdf_export
    from services.case_engine.db import Case, Evidence, SessionLocal

    async with SessionLocal() as db:
        cid  = _uuid.UUID(case_id)
        case = (await db.execute(select(Case).where(Case.case_id == cid))).scalar_one_or_none()
        rows = (await db.execute(select(Evidence).where(Evidence.case_id == cid))).scalars().all()

    if not case:
        raise ValueError(f"Case {case_id} not found")

    case_dict = {
        "case_id":         str(case.case_id),
        "status":          case.status,
        "complainant_type": case.complainant_type,
        "reported_loss":   case.reported_loss,
        "created_at":      case.created_at.isoformat() if case.created_at else None,
        "updated_at":      case.updated_at.isoformat() if case.updated_at else None,
        "anchor_tx_hashes": case.anchor_tx_hashes or [],
        "convergence":     case.convergence or {},
    }
    from shared.canonical import evidence_to_canonical_dict
    ev_list = [evidence_to_canonical_dict(r) for r in rows]
    audit_log = case.audit_log or []

    pdf_bytes = pdf_export.generate(case_dict, ev_list, audit_log)

    try:
        from shared.storage import ensure_buckets, get_presigned_url, upload_file
        ensure_buckets()
        key = f"cases/{case_id}/case_file.pdf"
        upload_file("pdfs", key, pdf_bytes, "application/pdf")
        return get_presigned_url("pdfs", key)
    except Exception:
        # MinIO unavailable — return base64 data URI as fallback
        import base64
        b64 = base64.b64encode(pdf_bytes).decode()
        return f"data:application/pdf;base64,{b64[:100]}...  (truncated)"
