"""Case Engine — Investigation orchestrator + blockchain anchoring. Port 8000."""

from __future__ import annotations

import asyncio
import io
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from services.case_engine.auth import router as auth_router
from services.case_engine.auth import users_router
from services.case_engine.convergence import (
    compute_and_save as compute_convergence_inline,
)
from services.case_engine.db import AuditLog, Case, Evidence, get_db
from services.case_engine.pdf_export import generate as generate_pdf
from services.case_engine.pdf_export import generate_freeze_json
from services.case_engine.state_machine import (
    InvalidTransition,
    auto_advance,
    transition,
)
from services.case_engine.tasks import anchor_evidence_task
from shared.auth import Role, TokenPayload, get_current_user, require_role
from shared.canonical import (
    CANONICALIZATION_VERSION,
    canonical_sha256,
    evidence_to_canonical_dict,
)
from shared.case_transfer import (
    MAX_ZIP_COMPRESSED_BYTES,
    export_case_package,
    import_case_package,
)
from shared.logging_config import setup_logger
from shared.middleware import (
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
)
from shared.observability import ServiceMetrics
from shared.plugins import (
    ModuleManifest,
    check_module_health,
    list_modules,
    register_module,
)
from shared.runtime_config import cors_origins, docs_kwargs
from shared.schemas import (
    CreateCaseRequest,
    ModuleEvidence,
)
from shared.webhooks import (
    dispatch_webhook_event,
    list_webhook_dlq,
    list_webhooks,
    register_webhook,
    remove_webhook,
)

logger = setup_logger("case-engine")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Case Engine startup complete (schema managed by Alembic).")
    yield
    logger.info("Case Engine shutting down cleanly...")


app = FastAPI(
    title="Case Engine",
    version="1.0.0",
    description="Investigation orchestrator & evidence ledger — Eye of Abyss",
    lifespan=lifespan,
    **docs_kwargs(),
)

_metrics = ServiceMetrics("case-engine")

# Hardened middlewares
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestLoggingMiddleware, metrics=_metrics)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)

app.include_router(auth_router)
app.include_router(users_router)

DB = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]


# ── Health & Readiness Probes ─────────────────────────────────────────────────

@app.get("/metrics", tags=["ops"])
def metrics():
    return _metrics.snapshot()


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok", "service": "case-engine", "version": "1.0.0"}


@app.get("/ready", tags=["ops"])
async def ready(db: DB):
    """Deep readiness probe verifying DB connectivity."""
    try:
        await db.execute(select(Case).limit(1))
        return {
            "status": "ready",
            "database": "connected",
            "service": "case-engine",
            "blockchain": os.getenv("BLOCKCHAIN_NETWORK", "polygon"),
        }
    except Exception as exc:
        logger.error(f"Readiness probe failed: {exc}")
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}")



# ── Case Scoping Helper ───────────────────────────────────────────────────────

def _can_access_case(case: Case, user: TokenPayload) -> bool:
    """Supervisors and Owners see all cases. Investigators/viewers see assigned/created only."""
    if user.role in (Role.SUPERVISOR.value, Role.OWNER.value):
        return True
    if case.created_by in (user.sub, user.email):
        return True
    assigned = case.modules_assigned or []
    if user.sub in assigned or user.email in assigned:
        return True
    return False


# ── Cases ─────────────────────────────────────────────────────────────────────

@app.post("/cases", status_code=status.HTTP_201_CREATED, tags=["cases"])
async def create_case(
    body: CreateCaseRequest,
    db: DB,
    user: Annotated[TokenPayload, Depends(require_role(Role.INVESTIGATOR, Role.SUPERVISOR, Role.OWNER))],
):
    case = Case(
        case_id=uuid.uuid4(),
        status="CREATED",
        created_by=user.sub,
        complainant_type=body.complainant_type,
        reported_loss=body.reported_loss,
        modules_assigned=body.modules_assigned,
        audit_log=[{"ts": datetime.now(UTC).isoformat(), "actor": user.sub, "action": "CREATED"}],
    )
    db.add(case)
    await db.commit()
    await db.refresh(case)
    return _case_response(case, evidence_count=0)


@app.get("/cases", tags=["cases"])
async def list_cases(
    db: DB,
    user: CurrentUser,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    if user.role in (Role.SUPERVISOR.value, Role.OWNER.value):
        stmt = select(Case).order_by(Case.created_at.desc()).limit(limit).offset(offset)
    else:
        stmt = (
            select(Case)
            .where(or_(Case.created_by == user.sub, Case.created_by == user.email))
            .order_by(Case.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    rows = (await db.execute(stmt)).scalars().all()
    results = []
    for c in rows:
        ev_count = len((await db.execute(
            select(Evidence).where(Evidence.case_id == c.case_id)
        )).scalars().all())
        results.append(_case_response(c, ev_count))
    return results


@app.get("/cases/{case_id}", tags=["cases"])
async def get_case(case_id: str, db: DB, user: CurrentUser):
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You are not assigned to or creator of this case")
    ev_count = len((await db.execute(
        select(Evidence).where(Evidence.case_id == case.case_id)
    )).scalars().all())
    return _case_response(case, ev_count)


# ── Evidence submission ───────────────────────────────────────────────────────

@app.post("/cases/{case_id}/evidence", status_code=status.HTTP_201_CREATED, tags=["evidence"])
async def submit_evidence(
    case_id: str,
    body: ModuleEvidence,
    db: DB,
    background_tasks: BackgroundTasks,
    user: Annotated[TokenPayload, Depends(require_role(Role.INVESTIGATOR, Role.SUPERVISOR, Role.OWNER))],
):
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You are not authorized to submit evidence to this case")

    now = datetime.now(UTC)
    if body.confidence is None:
        confidence_tier = "unknown"
    elif body.confidence >= 0.75:
        confidence_tier = "high"
    elif body.confidence >= 0.45:
        confidence_tier = "medium"
    else:
        confidence_tier = "low"

    verdict_code = body.verdict_code or f"{body.module_id.upper()}_VERDICT"
    ev = Evidence(
        evidence_id=body.evidence_id,
        case_id=case.case_id,
        module_id=body.module_id,
        created_at=now,
        submitted_at=now,
        submitted_by=user.sub,
        created_by=user.sub,
        verdict=body.verdict,
        verdict_code=verdict_code,
        confidence=body.confidence,
        confidence_tier=confidence_tier,
        payload=body.payload or {},
        provenance=body.provenance.model_dump(mode="json"),
        canonicalization_version=CANONICALIZATION_VERSION,
        artifacts=[a.model_dump(mode="json") for a in body.artifacts],
        hash_sha256="",
    )
    ev_hash = canonical_sha256(evidence_to_canonical_dict(ev, include_custody=False))
    ev.hash_sha256 = ev_hash

    # Reject duplicate evidence
    existing = (await db.execute(
        select(Evidence).where(Evidence.case_id == case.case_id, Evidence.hash_sha256 == ev_hash)
    )).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Evidence already submitted (duplicate hash)")

    db.add(ev)

    # Auto-advance state machine
    all_ev = (await db.execute(
        select(Evidence).where(Evidence.case_id == case.case_id)
    )).scalars().all()
    submitted_modules = [e.module_id for e in all_ev] + [body.module_id]

    next_status = auto_advance(case.status, submitted_modules, case.modules_assigned or [])
    if next_status:
        case.status = next_status
        case.updated_at = datetime.now(UTC)
        _append_audit(case, user.sub, f"AUTO_ADVANCE -> {next_status}")

    await db.commit()

    background_tasks.add_task(
        dispatch_webhook_event,
        "evidence.submitted",
        {
            "case_id": str(case.case_id),
            "evidence_id": str(ev.evidence_id),
            "module_id": ev.module_id,
            "hash_sha256": ev_hash,
            "confidence_tier": confidence_tier,
        },
    )
    if confidence_tier == "high":
        background_tasks.add_task(
            dispatch_webhook_event,
            "threat.high_alert",
            {
                "case_id": str(case.case_id),
                "evidence_id": str(ev.evidence_id),
                "module_id": ev.module_id,
                "confidence": ev.confidence,
                "verdict": ev.verdict,
            },
        )

    # Trigger convergence inline when 2+ modules have submitted
    if len(set(submitted_modules)) >= 2:
        try:
            signals = await compute_convergence_inline(str(case.case_id))
            if isinstance(signals, dict) and (signals.get("convergence_confidence") or 0) >= 0.75:
                background_tasks.add_task(
                    dispatch_webhook_event,
                    "threat.high_alert",
                    {
                        "case_id": str(case.case_id),
                        "source": "convergence",
                        "convergence": signals,
                    },
                )
        except Exception as conv_exc:
            logger.warning("Inline convergence failed for %s: %s", case.case_id, conv_exc)

    return {
        "evidence_id": str(ev.evidence_id),
        "hash_sha256": ev_hash,
        "case_status": case.status,
        "provenance": ev.provenance,
    }


# ── Convergence ───────────────────────────────────────────────────────────────

@app.get("/cases/{case_id}/convergence", tags=["convergence"])
async def get_convergence(case_id: str, db: DB, user: CurrentUser):
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    if not case.convergence:
        return {"case_id": case_id, "convergence": None, "note": "Not yet computed"}
    return {"case_id": case_id, "convergence": case.convergence}


# ── Anchoring ─────────────────────────────────────────────────────────────────

@app.post("/cases/{case_id}/anchor", tags=["blockchain"])
async def anchor_case(
    case_id: str,
    db: DB,
    background_tasks: BackgroundTasks,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    """SUPERVISOR+ — triggers Polygon anchoring for all unanchored evidence."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")

    if case.status not in ("READY_TO_ANCHOR", "CONVERGENCE_COMPUTED", "EVIDENCE_SUBMITTED"):
        raise HTTPException(status_code=400, detail=f"Cannot anchor from status '{case.status}'. Approve first.")

    unanchored = (await db.execute(
        select(Evidence).where(
            Evidence.case_id == case.case_id,
            Evidence.chain_anchor.is_(None),
        )
    )).scalars().all()

    if not unanchored:
        raise HTTPException(status_code=400, detail="No unanchored evidence found")

    queued = 0
    errors: list[str] = []
    if os.getenv("ANCHOR_INLINE", "0") == "1":
        from services.case_engine.anchoring.anchor import anchor_evidence
        for ev in unanchored:
            try:
                ev_dict = evidence_to_canonical_dict(ev)
                res = await anchor_evidence(ev_dict, db_session=db)
                tx_hash = res.get("tx_hash")
                if not tx_hash:
                    raise RuntimeError("Empty tx_hash returned")
                hashes = list(case.anchor_tx_hashes or [])
                if tx_hash not in hashes:
                    hashes.append(tx_hash)
                case.anchor_tx_hashes = hashes
                queued += 1
            except Exception as exc:
                errors.append(f"{ev.evidence_id}: {exc}")
    else:
        for ev in unanchored:
            try:
                anchor_evidence_task.delay(str(ev.evidence_id), case_id, evidence_to_canonical_dict(ev))
                queued += 1
            except Exception as exc:
                errors.append(f"{ev.evidence_id}: {exc}")

    if queued == 0:
        _metrics.record_provider(ok=False)
        raise HTTPException(
            status_code=503,
            detail=f"Anchoring unavailable: {'; '.join(errors) or 'no tasks queued'}",
        )

    case.updated_at = datetime.now(UTC)
    if errors:
        await _audit(db, case, user.sub, "ANCHOR_PARTIAL", {"evidence_queued": queued, "errors": errors})
    else:
        await _audit(db, case, user.sub, "ANCHOR_TRIGGERED", {"evidence_queued": queued})
    await db.commit()

    if os.getenv("ANCHOR_INLINE", "0") == "1" and not errors:
        _metrics.record_provider(ok=True)
        background_tasks.add_task(
            dispatch_webhook_event,
            "case.anchored",
            {
                "case_id": case_id,
                "anchor_tx_hashes": case.anchor_tx_hashes or [],
                "evidence_count": queued,
            },
        )

    return {
        "case_id": case_id,
        "status": case.status,
        "evidence_queued": queued,
        "errors": errors,
        "note": "Anchoring tasks queued — poll /cases/{id} for ANCHORED status",
    }


@app.get("/cases/{case_id}/evidence/{evidence_id}/verify", tags=["blockchain"])
async def verify_evidence(case_id: str, evidence_id: str, db: DB, user: CurrentUser):
    """Verifies on-chain anchoring status of an evidence item against EvidenceRegistry."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    try:
        ev_uid = uuid.UUID(evidence_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid evidence_id format")

    ev = (await db.execute(
        select(Evidence).where(Evidence.case_id == case.case_id, Evidence.evidence_id == ev_uid)
    )).scalar_one_or_none()
    if not ev:
        raise HTTPException(status_code=404, detail="Evidence not found")

    from services.case_engine.anchoring.anchor import verify_evidence_onchain
    verification = await asyncio.to_thread(verify_evidence_onchain, ev.hash_sha256)
    return {
        "evidence_id": str(ev.evidence_id),
        "case_id": str(case.case_id),
        "hash_sha256": ev.hash_sha256,
        "chain_anchor": ev.chain_anchor,
        "ipfs_cid": ev.ipfs_cid,
        "onchain_verification": verification,
    }



# ── Supervisor approval ───────────────────────────────────────────────────────

@app.post("/cases/{case_id}/approve", tags=["cases"])
async def approve_case(
    case_id: str,
    db: DB,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    """SUPERVISOR/OWNER approves case for anchoring → transitions to READY_TO_ANCHOR."""
    case = await _get_case_or_404(case_id, db)
    allowed = {"ACTIVE", "EVIDENCE_SUBMITTED", "CONVERGENCE_COMPUTED"}
    if case.status not in allowed:
        raise HTTPException(status_code=400, detail=f"Cannot approve from status '{case.status}'")
    case.status = "READY_TO_ANCHOR"
    case.updated_at = datetime.now(UTC)
    await _audit(db, case, user.sub, "APPROVED_FOR_ANCHORING")
    await db.commit()
    return {"case_id": case_id, "status": case.status}


# ── Export (real PDF, streaming) ──────────────────────────────────────────────

@app.get("/cases/{case_id}/export", tags=["export"])
async def export_case(
    case_id: str,
    db: DB,
    user: CurrentUser,
):
    """Return PDF bytes directly as a streaming response."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    rows = (await db.execute(select(Evidence).where(Evidence.case_id == case.case_id))).scalars().all()
    audit_rows = (await db.execute(
        select(AuditLog).where(AuditLog.case_id == case.case_id)
    )).scalars().all()

    case_dict = {
        "case_id":          str(case.case_id),
        "status":           case.status,
        "complainant_type": case.complainant_type,
        "reported_loss":    case.reported_loss,
        "created_at":       case.created_at.isoformat() if case.created_at else None,
        "updated_at":       case.updated_at.isoformat() if case.updated_at else None,
        "anchor_tx_hashes": case.anchor_tx_hashes or [],
        "convergence":      case.convergence or {},
    }
    ev_list = [evidence_to_canonical_dict(r) for r in rows]
    audit_log = [
        {"ts": a.timestamp.isoformat(), "actor": a.actor, "action": a.action}
        for a in audit_rows
    ] + (case.audit_log or [])

    pdf_bytes = generate_pdf(case_dict, ev_list, audit_log)
    await _audit(db, case, user.sub, "EXPORTED_PDF")
    await db.commit()

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="case_{case_id[:8]}.pdf"'},
    )


# ── Freeze request ────────────────────────────────────────────────────────────

@app.get("/cases/{case_id}/freeze-request", tags=["export"])
async def freeze_request(
    case_id: str,
    db: DB,
    user: CurrentUser,
    fmt: str = "json",
):
    """Return freeze-request draft as JSON or PDF."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    rows = (await db.execute(select(Evidence).where(Evidence.case_id == case.case_id))).scalars().all()
    audit_rows = (await db.execute(select(AuditLog).where(AuditLog.case_id == case.case_id))).scalars().all()

    case_dict = {
        "case_id": str(case.case_id), "status": case.status,
        "complainant_type": case.complainant_type, "reported_loss": case.reported_loss,
        "created_at": case.created_at.isoformat() if case.created_at else None,
        "updated_at": case.updated_at.isoformat() if case.updated_at else None,
        "anchor_tx_hashes": case.anchor_tx_hashes or [], "convergence": case.convergence or {},
    }
    ev_list = [evidence_to_canonical_dict(r) for r in rows]

    await _audit(db, case, user.sub, "FREEZE_REQUEST_GENERATED", {"fmt": fmt})
    await db.commit()

    if fmt == "pdf":
        audit_log = [{"ts": a.timestamp.isoformat(), "actor": a.actor, "action": a.action} for a in audit_rows]
        pdf_bytes = generate_pdf(case_dict, ev_list, audit_log, freeze_mode=True)
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="freeze_request_{case_id[:8]}.pdf"'},
        )

    return generate_freeze_json(case_dict, ev_list)


# ── Audit log endpoint ────────────────────────────────────────────────────────

@app.get("/cases/{case_id}/audit", tags=["cases"])
async def get_audit_log(case_id: str, db: DB, user: CurrentUser):
    """Return full audit trail from AuditLog table."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    rows = (await db.execute(
        select(AuditLog).where(AuditLog.case_id == case.case_id)
    )).scalars().all()
    return [
        {"log_id": str(r.log_id), "actor": r.actor, "action": r.action,
         "detail": r.detail, "timestamp": r.timestamp.isoformat()}
        for r in rows
    ]


# ── Manual state transition (supervisor override) ─────────────────────────────

@app.post("/cases/{case_id}/transition", tags=["cases"])
async def manual_transition(
    case_id: str,
    target_status: str,
    db: DB,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    try:
        new_status = transition(case.status, target_status)
    except InvalidTransition as e:
        raise HTTPException(status_code=400, detail=str(e))

    case.status = new_status
    case.updated_at = datetime.now(UTC)
    _append_audit(case, user.sub, f"MANUAL -> {new_status}")
    await db.commit()
    return {"case_id": case_id, "status": case.status}


# ── Module Plugins ────────────────────────────────────────────────────────────

@app.get("/modules", tags=["plugins"])
async def get_modules(user: CurrentUser):
    """List all registered investigation modules and their live connectivity."""
    modules = list_modules()
    results = []
    for m in modules:
        health = check_module_health(m.module_id)
        results.append({**m.model_dump(), "live_status": health["status"]})
    return results


@app.post("/modules/register", status_code=status.HTTP_201_CREATED, tags=["plugins"])
async def register_new_module(
    manifest: ModuleManifest,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    """Register a new investigation plugin module dynamically."""
    registered = register_module(manifest)
    return {"status": "registered", "module": registered.model_dump()}


# ── Webhook Subscriptions ─────────────────────────────────────────────────────

class WebhookCreateRequest(BaseModel):
    url: str
    secret: str | None = None
    events: list[str] = ["*"]


@app.get("/webhooks", tags=["webhooks"])
async def get_webhooks(user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))]):
    """List all registered webhook subscriptions."""
    return list_webhooks()


@app.post("/webhooks/subscribe", status_code=status.HTTP_201_CREATED, tags=["webhooks"])
async def subscribe_webhook(
    req: WebhookCreateRequest,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    """Subscribe an external URL to case lifecycle and threat alerts."""
    sub = register_webhook(url=req.url, secret=req.secret, events=req.events)
    return sub


@app.get("/webhooks/dlq", tags=["webhooks"])
async def get_webhook_dlq(user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))]):
    """Inspect failed webhook deliveries in the dead-letter queue."""
    return list_webhook_dlq()


@app.delete("/webhooks/{webhook_id}", tags=["webhooks"])
async def delete_webhook(
    webhook_id: str,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
):
    """Unsubscribe a webhook."""
    removed = remove_webhook(webhook_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Webhook subscription not found")
    return {"status": "removed", "id": webhook_id}


# ── Full Case Package Transfer (Export/Import) ────────────────────────────────

@app.get("/cases/{case_id}/package", tags=["export"])
async def download_case_package(case_id: str, db: DB, user: CurrentUser):
    """Export complete case package (metadata + evidence + proofs + artifacts) as a signed ZIP archive."""
    case = await _get_case_or_404(case_id, db)
    if not _can_access_case(case, user):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this case")
    rows = (await db.execute(select(Evidence).where(Evidence.case_id == case.case_id))).scalars().all()
    
    case_dict = {
        "case_id": str(case.case_id),
        "status": case.status,
        "complainant_type": case.complainant_type,
        "reported_loss": case.reported_loss,
        "modules_assigned": case.modules_assigned or [],
        "convergence": case.convergence or {},
        "anchor_tx_hashes": case.anchor_tx_hashes or [],
        "created_at": case.created_at.isoformat() if case.created_at else None,
        "updated_at": case.updated_at.isoformat() if case.updated_at else None,
        "created_by": case.created_by,
        "audit_log": case.audit_log or [],
    }
    
    ev_list = [evidence_to_canonical_dict(r) for r in rows]
    
    zip_bytes = export_case_package(case_dict, ev_list)
    await _audit(db, case, user.sub, "EXPORTED_PACKAGE")
    await db.commit()
    
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="eob_case_{case_id[:8]}.zip"'},
    )


@app.post("/cases/import", status_code=status.HTTP_201_CREATED, tags=["cases"])
async def import_case(
    db: DB,
    user: Annotated[TokenPayload, Depends(require_role(Role.SUPERVISOR, Role.OWNER))],
    file: UploadFile = File(...),
):
    """Import a verified case package ZIP as an unverified draft (CREATED, owner=importer)."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_ZIP_COMPRESSED_BYTES:
            raise HTTPException(status_code=413, detail="Case archive exceeds upload limit")
        chunks.append(chunk)
    zip_content = b"".join(chunks)

    try:
        case_dict, evidence_list, artifacts = import_case_package(zip_content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid package archive: {exc}")

    case_uid = uuid.UUID(case_dict.get("case_id", str(uuid.uuid4())))

    # Check if case already exists
    existing = (await db.execute(select(Case).where(Case.case_id == case_uid))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Case {case_uid} already exists in database")

    claimed_anchors = list(case_dict.get("anchor_tx_hashes", []) or [])
    case = Case(
        case_id=case_uid,
        status="CREATED",
        created_by=user.sub,
        complainant_type=case_dict.get("complainant_type", ""),
        reported_loss=case_dict.get("reported_loss"),
        modules_assigned=case_dict.get("modules_assigned", []),
        convergence=case_dict.get("convergence"),
        anchor_tx_hashes=[],
        audit_log=list(case_dict.get("audit_log", [])) + [
            {
                "ts": datetime.now(UTC).isoformat(),
                "actor": user.sub,
                "action": "IMPORTED_PACKAGE",
                "anchors_unverified": True,
                "claimed_anchor_tx_hashes": claimed_anchors,
            }
        ],
    )
    db.add(case)

    for ev in evidence_list:
        db_ev = Evidence(
            evidence_id=uuid.UUID(ev["evidence_id"]) if "evidence_id" in ev else uuid.uuid4(),
            case_id=case_uid,
            module_id=ev["module_id"],
            submitted_by=user.sub,
            created_by=user.sub,
            verdict=ev.get("verdict", ""),
            verdict_code=ev.get("verdict_code", "MATCH"),
            confidence=ev.get("confidence"),
            confidence_tier=ev.get("confidence_tier", "unknown"),
            artifacts=ev.get("artifacts", []),
            hash_sha256=ev.get("hash_sha256", ""),
            chain_anchor=None,
            ipfs_cid=ev.get("ipfs_cid"),
            payload=ev.get("payload", {}),
            provenance=ev.get("provenance", {}),
            canonicalization_version=ev.get("canonicalization_version", CANONICALIZATION_VERSION),
        )
        db.add(db_ev)

    await db.commit()
    await db.refresh(case)
    logger.info(f"Imported case {case_uid} as draft with {len(evidence_list)} evidence items (anchors unverified)")
    return _case_response(case, len(evidence_list))


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _get_case_or_404(case_id: str, db: AsyncSession) -> Case:
    try:
        uid = uuid.UUID(case_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid case_id format")
    row = (await db.execute(select(Case).where(Case.case_id == uid))).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
    return row


def _case_response(case: Case, evidence_count: int) -> dict:
    return {
        "case_id":          str(case.case_id),
        "status":           case.status,
        "created_at":       case.created_at.isoformat() if case.created_at else None,
        "updated_at":       case.updated_at.isoformat() if case.updated_at else None,
        "created_by":       case.created_by,
        "complainant_type": case.complainant_type,
        "reported_loss":    case.reported_loss,
        "modules_assigned": case.modules_assigned or [],
        "convergence":      case.convergence,
        "anchor_tx_hashes": case.anchor_tx_hashes or [],
        "evidence_count":   evidence_count,
    }


def _append_audit(case: Case, actor: str, action: str):
    log = list(case.audit_log or [])
    log.append({"ts": datetime.now(UTC).isoformat(), "actor": actor, "action": action})
    case.audit_log = log


async def _audit(db: AsyncSession, case: Case, actor: str, action: str, detail: dict = None):
    """Write to both the JSON column and the AuditLog table."""
    _append_audit(case, actor, action)
    db.add(AuditLog(
        case_id=case.case_id,
        actor=actor,
        action=action,
        detail=detail or {},
        timestamp=datetime.now(UTC),
    ))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
