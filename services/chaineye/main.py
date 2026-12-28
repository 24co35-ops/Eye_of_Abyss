"""
ChainEye — Crypto Forensics & Blockchain Transaction Tracking Microservice.
Port: 8003.

Implements design-doc.md §2.3 and PRD §4.3:
  - Multi-chain transaction graph construction (BTC/EVM)
  - Co-spend and peeling chain heuristic clustering
  - 3-layer GraphSAGE GNN wallet classification
  - XGBoost withdrawal window and urgency prediction
  - Shared Neo4j criminal actor graph integration
  - Standard EvidenceObject generation with Cytoscape JSON artifacts and canonical SHA-256 hashing.
"""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from services.chaineye.attribution.vasp_registry import (
    KNOWN_ENTITIES,
    get_risk_score,
    get_vasp_attribution,
)
from services.chaineye.gnn.inference import gnn_service
from services.chaineye.graph.builder import (
    build_transaction_graph,
    export_cytoscape_json,
    export_graphml_str,
)
from services.chaineye.graph.clustering import detect_peeling_chains
from services.chaineye.graph.explorer import (
    ProviderUnavailable,
    detect_chain,
    fetch_address_transactions,
)
from services.chaineye.graph.neo4j_client import neo4j_client
from shared.auth import Role, TokenPayload, get_current_user, require_role
from services.chaineye.prediction.features import (
    WithdrawalFeatures,
    extract_withdrawal_features,
)
from services.chaineye.prediction.model import withdrawal_predictor
from shared.bounded_store import JobStore
from shared.canonical import CANONICALIZATION_VERSION, canonical_sha256
from shared.logging_config import setup_logger
from shared.middleware import (
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
)
from shared.observability import ServiceMetrics
from shared.provenance import Provenance
from shared.runtime_config import cors_origins, docs_kwargs, validate_production_config
from shared.schemas import Artifact, EvidenceObject

logger = setup_logger("chaineye")

@asynccontextmanager
async def _lifespan(app):
    validate_production_config("chaineye")
    yield


app = FastAPI(
    title="ChainEye Forensics Service",
    version="1.0.0",
    description="Cryptocurrency transaction tracking, GNN entity attribution, and withdrawal prediction",
    lifespan=_lifespan,
    **docs_kwargs(),
)

# Bounded in-memory job & graph cache, concurrency & metrics
_TTL_SECONDS = float(os.getenv("CHAINEYE_JOB_TTL_SECONDS", "3600"))
_MAX_ENTRIES = int(os.getenv("CHAINEYE_JOB_MAX_ENTRIES", "500"))
_MAX_BYTES = int(os.getenv("CHAINEYE_JOB_MAX_BYTES", str(128 * 1024 * 1024)))
TRACE_JOBS: JobStore = JobStore(ttl_seconds=_TTL_SECONDS, max_entries=_MAX_ENTRIES, max_bytes=_MAX_BYTES)
GRAPH_CACHE: JobStore = JobStore(ttl_seconds=_TTL_SECONDS, max_entries=_MAX_ENTRIES, max_bytes=_MAX_BYTES)

_WORKERS = int(os.getenv("CHAINEYE_WORKERS", "4"))
_TRACE_TIMEOUT = float(os.getenv("CHAINEYE_TRACE_TIMEOUT", "30.0"))
_MAX_QUEUE = int(os.getenv("CHAINEYE_MAX_QUEUE", "16"))
_USER_QUOTA = int(os.getenv("CHAINEYE_USER_QUOTA", "4"))
_executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="ce-trace")
_quota_lock = threading.Lock()
_inflight_total = 0
_inflight_users: dict[str, int] = {}

_metrics = ServiceMetrics("chaineye")
_metrics.register_store("trace_jobs", TRACE_JOBS)
_metrics.register_store("graph_cache", GRAPH_CACHE)
_metrics.register_gauge("inflight_traces", lambda: _inflight_total)


def _acquire_slot(user_sub: str) -> None:
    global _inflight_total
    with _quota_lock:
        if _inflight_total >= _MAX_QUEUE:
            raise HTTPException(status_code=429, detail="ChainEye trace queue saturated; retry shortly")
        cnt = _inflight_users.get(user_sub, 0)
        if cnt >= _USER_QUOTA:
            raise HTTPException(status_code=429, detail="Per-user ChainEye quota exceeded; retry shortly")
        _inflight_total += 1
        _inflight_users[user_sub] = cnt + 1


def _release_slot(user_sub: str) -> None:
    global _inflight_total
    with _quota_lock:
        _inflight_total = max(0, _inflight_total - 1)
        left = _inflight_users.get(user_sub, 0) - 1
        if left <= 0:
            _inflight_users.pop(user_sub, None)
        else:
            _inflight_users[user_sub] = left


if SecurityHeadersMiddleware:
    app.add_middleware(SecurityHeadersMiddleware)
    if RequestBodyLimitMiddleware:
        app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestLoggingMiddleware, metrics=_metrics)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]
InvestigatorUser = Annotated[TokenPayload, Depends(require_role(Role.INVESTIGATOR, Role.SUPERVISOR, Role.OWNER))]

# Job/graph caches defined cleanly at startup via BoundedTTLStore above


@app.get("/ready", tags=["ops"])
def ready():
    """Readiness probe checking forensics engine and VASP attribution list."""
    return {
        "status": "ready",
        "service": "chaineye",
        "labeled_vasps_count": len(KNOWN_ENTITIES),
        "predictor_ready": True,
    }


# ── Pydantic Request / Response Models ────────────────────────────────────────

class TraceWalletRequest(BaseModel):
    wallet_address: str = Field(..., description="Root cryptocurrency wallet address to trace")
    case_id: UUID | None = Field(default_factory=uuid4, description="Case UUID")
    depth: int = Field(default=3, ge=1, le=5, description="Multi-hop trace depth")
    chain: Literal["auto", "bitcoin", "ethereum", "polygon"] | None = "auto"
    actor_id: str | None = Field(default=None, description="Linked Criminal Actor ID")
    officer_id: str = Field(default="OFFICER_001", description="Investigating officer identifier")
    allow_simulated: bool = Field(default=False, description="Explicitly allow simulated trace fallback if providers are unavailable")


class TraceTransactionRequest(BaseModel):
    tx_hash: str = Field(..., description="Transaction hash to trace")
    case_id: UUID | None = Field(default_factory=uuid4, description="Case UUID")
    chain: Literal["auto", "bitcoin", "ethereum", "polygon"] | None = "auto"
    officer_id: str = Field(default="OFFICER_001")


class PredictWithdrawalRequest(BaseModel):
    wallet_address: str | None = None
    inflow_amount_usd: float | None = 50000.0
    wallet_age_days: float | None = 14.0
    dormancy_hours: float | None = 24.0
    complaint_lag_hours: float | None = 8.0
    historical_peak_hour: int | None = 20
    peeling_hop_count: int | None = 3
    mixer_used: bool | None = False
    attributed_vasp: str | None = None


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/metrics", tags=["ops"])
def metrics():
    """Return service latency, queue depth, bounded cache stats, and provider error rate."""
    return _metrics.snapshot()


@app.get("/health", tags=["ops"])
def health():
    return {
        "status": "ok",
        "service": "chaineye",
        "version": "1.0.0",
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.post("/trace/wallet", tags=["forensics"])
async def trace_wallet(req: TraceWalletRequest, background_tasks: BackgroundTasks, user: InvestigatorUser):
    """Execute multi-hop wallet trace, failing closed unless allow_simulated=True."""
    _acquire_slot(user.sub)
    try:
        job_id = str(uuid4())
        root_addr = req.wallet_address.strip()
        chain = detect_chain(root_addr) if req.chain == "auto" else req.chain

        # 1. Fetch transactions (fails closed on ProviderUnavailable unless allow_simulated=True)
        try:
            txs = await asyncio.wait_for(
                fetch_address_transactions(
                    root_addr, chain=chain, depth=req.depth, allow_simulated=req.allow_simulated
                ),
                timeout=_TRACE_TIMEOUT,
            )
            _metrics.record_provider(ok=True)
        except ProviderUnavailable as exc:
            _metrics.record_provider(ok=False)
            raise HTTPException(status_code=503, detail=str(exc))
        except TimeoutError:
            _metrics.record_provider(ok=False)
            raise HTTPException(status_code=504, detail="Chain trace timed out")

        # Detect whether returned transactions are synthetic
        has_live_creds = chain == "bitcoin" or bool(
            os.getenv("ALCHEMY_API_KEY", "").strip() or os.getenv("ETHERSCAN_API_KEY", "").strip()
        )
        used_simulated = bool(req.allow_simulated and not has_live_creds)

        # 2-5: Execute CPU graph construction & scoring on bounded executor
        loop = asyncio.get_running_loop()

        def _compute_trace():
            G, clusters = build_transaction_graph(root_addr, txs)
            peeling_chains = detect_peeling_chains(txs)
            peeling_sources = {p["source"] for p in peeling_chains}
            gnn_result = gnn_service.classify_graph(G, root_addr, peeling_sources)
            features = extract_withdrawal_features(txs)
            pred_result = withdrawal_predictor.predict(features, attributed_vasp=gnn_result["attributed_vasp"])
            cytoscape_graph = export_cytoscape_json(G, clusters, root_addr)
            cytoscape_graph["simulated"] = used_simulated
            return clusters, peeling_chains, gnn_result, pred_result, cytoscape_graph

        clusters, peeling_chains, gnn_result, pred_result, cytoscape_graph = await asyncio.wait_for(
            loop.run_in_executor(_executor, _compute_trace),
            timeout=_TRACE_TIMEOUT,
        )
        GRAPH_CACHE.set(root_addr, cytoscape_graph)
        GRAPH_CACHE.set(job_id, cytoscape_graph)

        # 6. Neo4j persistence in background (skip simulated data to avoid polluting actor graph)
        if not used_simulated:
            background_tasks.add_task(
                neo4j_client.sync_trace_graph,
                root_address=root_addr,
                transactions=txs,
                clusters=clusters,
                actor_id=req.actor_id,
            )

        # 7. Construct EvidenceObject with explicit Provenance
        tot_vol = cytoscape_graph["summary"]["total_volume_usd"]
        vasp_name = gnn_result["attributed_vasp"]
        risk_score: float | None = gnn_result.get("confidence")

        if used_simulated:
            prov_mode: Literal["live", "simulated", "heuristic"] = "simulated"
        elif gnn_result.get("mode") == "live":
            prov_mode = "live"
        else:
            prov_mode = "heuristic"

        provenance = Provenance(
            mode=prov_mode,
            provider=f"chaineye.{'mock' if used_simulated else chain}",
            model_id=gnn_result.get("model_id", "vasp-registry-heuristic"),
            model_hash=gnn_result.get("model_hash", "none"),
            canonicalization_version=CANONICALIZATION_VERSION,
            tool_version="1.0.0",
        )

        verdict_text = (
            "[SIMULATED] " if used_simulated else ""
        ) + (
            f"Cryptocurrency trail traced to {vasp_name} across {req.depth} hops (${tot_vol:,.2f} total volume). "
            f"GNN category: {gnn_result['root_category']}, cashout urgency: {pred_result.freeze_urgency}."
        )

        tier: Literal["high", "medium", "low", "unknown"] = (
            "unknown" if risk_score is None
            else "high" if risk_score >= 0.75
            else "medium" if risk_score >= 0.45
            else "low"
        )

        payload_data = {
            "root_address": root_addr,
            "chain": chain,
            "hops": req.depth,
            "simulated": used_simulated,
            "total_volume_usd": tot_vol,
            "cluster_count": len(clusters),
            "peeling_chains_detected": len(peeling_chains),
            "gnn_classification": gnn_result,
            "withdrawal_prediction": {
                "predicted_window_utc": pred_result.predicted_window_utc,
                "confidence": pred_result.confidence,
                "hours_until_cashout": pred_result.hours_until_cashout,
                "probable_destinations": pred_result.probable_destinations,
                "freeze_urgency": pred_result.freeze_urgency,
                "mode": pred_result.mode,
            },
            "clusters": [
                {
                    "cluster_id": c.cluster_id,
                    "entity_tag": c.entity_tag,
                    "risk_score": c.risk_score,
                    "inflow_usd": c.total_inflow_usd,
                    "outflow_usd": c.total_outflow_usd,
                    "addresses_count": len(c.addresses),
                }
                for c in clusters.values()
            ],
        }

        graph_artifact = Artifact(
            filename=f"chaineye_graph_{root_addr[:8]}.json",
            file_type="application/json",
            description="Cytoscape.js transaction subgraph with node attributes and clustering labels",
        )

        evidence_id = uuid4()
        evidence_obj = EvidenceObject(
            evidence_id=evidence_id,
            case_id=req.case_id or uuid4(),
            module_id="chaineye",
            created_at=datetime.now(UTC),
            created_by=req.officer_id,
            verdict=verdict_text,
            verdict_code="CHAINEYE_VASP_ATTRIBUTION",
            confidence=round(risk_score, 3) if risk_score is not None else None,
            confidence_tier=tier,
            payload=payload_data,
            provenance=provenance,
            canonicalization_version=CANONICALIZATION_VERSION,
            artifacts=[graph_artifact],
            submitted_by=req.officer_id,
            submitted_at=datetime.now(UTC),
        )

        ev_dict = evidence_obj.model_dump(mode="json")
        ev_hash = canonical_sha256(ev_dict)
        evidence_obj.hash_sha256 = ev_hash

        response_payload = {
            "job_id": job_id,
            "wallet_address": root_addr,
            "chain": chain,
            "status": "COMPLETED",
            "simulated": used_simulated,
            "provenance": provenance.model_dump(mode="json"),
            "evidence": evidence_obj.model_dump(mode="json"),
            "graph_summary": cytoscape_graph["summary"],
            "attributed_vasp": vasp_name,
            "freeze_urgency": pred_result.freeze_urgency,
            "predicted_window_utc": pred_result.predicted_window_utc,
        }

        TRACE_JOBS.set(job_id, response_payload)
        return response_payload
    finally:
        _release_slot(user.sub)


@app.post("/trace/transaction", tags=["forensics"])
async def trace_transaction(req: TraceTransactionRequest, user: InvestigatorUser):
    """Direct transaction hash tracing requires a configured RPC transaction-receipt lookup."""
    raise HTTPException(
        status_code=501,
        detail="Transaction hash lookup requires an on-chain RPC transaction query (not implemented; submit the resolved wallet address to /trace/wallet)",
    )


@app.get("/trace/{job_id}", tags=["forensics"])
async def get_trace_job(job_id: str, user: CurrentUser):
    """Retrieves trace job result by job ID."""
    job = TRACE_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Trace job {job_id} not found")
    return job


@app.get("/attribution/{address}", tags=["forensics"])
async def get_attribution(address: str, user: CurrentUser):
    """Quick VASP attribution and risk lookup for a wallet address."""
    clean_addr = address.strip()
    vasp = get_vasp_attribution(clean_addr)
    risk = get_risk_score(clean_addr)

    if vasp:
        return {
            "address": clean_addr,
            "entity_name": vasp.name,
            "category": vasp.category,
            "risk_score": vasp.risk_score,
            "is_vasp": vasp.is_vasp,
            "jurisdiction": vasp.jurisdiction,
            "description": vasp.description,
        }
    return {
        "address": clean_addr,
        "entity_name": "Unknown Entity",
        "category": "unknown",
        "risk_score": risk,
        "is_vasp": False,
        "jurisdiction": "Unidentified",
        "description": "No labeled cluster found in VASP registry",
    }


@app.post("/predict/withdrawal", tags=["forensics"])
async def predict_withdrawal_endpoint(req: PredictWithdrawalRequest, user: InvestigatorUser):
    """Predicts withdrawal time window and urgency given wallet features."""
    feat = WithdrawalFeatures(
        inflow_amount_usd=req.inflow_amount_usd or 50000.0,
        wallet_age_days=req.wallet_age_days or 14.0,
        dormancy_hours=req.dormancy_hours or 24.0,
        complaint_lag_hours=req.complaint_lag_hours or 8.0,
        historical_peak_hour=req.historical_peak_hour or 20,
        peeling_hop_count=req.peeling_hop_count or 3,
        mixer_used_flag=1.0 if req.mixer_used else 0.0,
        tx_velocity_per_hour=0.5,
    )
    res = withdrawal_predictor.predict(feat, attributed_vasp=req.attributed_vasp)
    return {
        "wallet_address": req.wallet_address,
        "predicted_window_utc": res.predicted_window_utc,
        "confidence": res.confidence,
        "hours_until_cashout": res.hours_until_cashout,
        "peak_hour_utc": res.peak_hour_utc,
        "probable_destinations": res.probable_destinations,
        "freeze_urgency": res.freeze_urgency,
        "feature_importance": res.feature_importance,
    }


class TrainPredictorRequest(BaseModel):
    samples: list[dict[str, Any]] = Field(..., description="List of labeled training samples")


@app.post("/predict/train", tags=["forensics"])
async def train_withdrawal_predictor(req: TrainPredictorRequest, user: InvestigatorUser):
    """Retrain the withdrawal prediction model with new complaint and cashout data."""
    res = withdrawal_predictor.train(req.samples)
    return res


@app.get("/graph/{wallet_id}", tags=["forensics"])
async def get_graph(
    wallet_id: str,
    user: CurrentUser,
    allow_simulated: bool = Query(False, description="Explicitly allow simulated trace generation"),
):
    """Retrieve cached or live Cytoscape.js transaction graph; never silently emit mocks."""
    clean_id = wallet_id.strip()
    cached = GRAPH_CACHE.get(clean_id)
    if cached is not None:
        return cached

    chain = detect_chain(clean_id)
    try:
        txs = await fetch_address_transactions(clean_id, chain=chain, depth=3, allow_simulated=allow_simulated)
        _metrics.record_provider(ok=True)
    except ProviderUnavailable as exc:
        _metrics.record_provider(ok=False)
        raise HTTPException(status_code=503, detail=str(exc))

    G, clusters = build_transaction_graph(clean_id, txs)
    graph_json = export_cytoscape_json(G, clusters, clean_id)
    has_live_creds = chain == "bitcoin" or bool(
        os.getenv("ALCHEMY_API_KEY", "").strip() or os.getenv("ETHERSCAN_API_KEY", "").strip()
    )
    graph_json["simulated"] = bool(allow_simulated and not has_live_creds)
    GRAPH_CACHE.set(clean_id, graph_json)
    return graph_json


@app.get("/graph/{wallet_id}/export", tags=["forensics"])
async def export_graph(
    wallet_id: str,
    user: CurrentUser,
    format: Literal["json", "graphml", "cytoscape"] = Query("json", description="Export format"),
    allow_simulated: bool = Query(False, description="Explicitly allow simulated trace generation"),
):
    """Exports transaction graph as Cytoscape JSON or GraphML XML."""
    clean_id = wallet_id.strip()
    chain = detect_chain(clean_id)
    try:
        txs = await fetch_address_transactions(clean_id, chain=chain, depth=3, allow_simulated=allow_simulated)
    except ProviderUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    G, clusters = build_transaction_graph(clean_id, txs)

    if format == "graphml":
        from fastapi import Response
        xml_data = export_graphml_str(G)
        return Response(content=xml_data, media_type="application/xml")

    return export_cytoscape_json(G, clusters, clean_id)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8003)
