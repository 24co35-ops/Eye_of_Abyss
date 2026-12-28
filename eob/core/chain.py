"""Pure blockchain trace wrapper enforcing fail-closed provider checks unless --simulate."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from eob.core.canonical import CANONICALIZATION_VERSION, canonical_sha256
from eob.core.config import EOBConfig
from eob.core.errors import ProviderUnavailableError, UsageError


def trace(
    wallet_address: str,
    config: EOBConfig,
    *,
    case_id: str | None = None,
    chain: Literal["auto", "bitcoin", "ethereum", "polygon"] = "auto",
    depth: int = 3,
) -> dict[str, Any]:
    root_addr = (wallet_address or "").strip()
    if not root_addr:
        raise UsageError("wallet_address cannot be empty")
    if not (1 <= depth <= 5):
        raise UsageError("depth must be between 1 and 5")

    from services.chaineye.gnn.inference import gnn_service
    from services.chaineye.graph.builder import (
        build_transaction_graph,
        export_cytoscape_json,
    )
    from services.chaineye.graph.clustering import detect_peeling_chains
    from services.chaineye.graph.explorer import (
        ProviderUnavailable,
        detect_chain,
        fetch_address_transactions,
    )
    from services.chaineye.prediction.features import extract_withdrawal_features
    from services.chaineye.prediction.model import withdrawal_predictor
    from shared.provenance import Provenance
    from shared.schemas import Artifact, EvidenceObject

    target_chain = detect_chain(root_addr) if chain == "auto" else chain
    if config.offline and not config.simulate:
        raise ProviderUnavailableError(
            "Offline mode enabled and --simulate not set; refusing live blockchain RPC/API query."
        )

    try:
        txs = asyncio.run(
            fetch_address_transactions(
                root_addr,
                chain=target_chain,
                depth=depth,
                allow_simulated=config.simulate,
            )
        )
    except ProviderUnavailable as exc:
        raise ProviderUnavailableError(str(exc)) from exc

    has_live_creds = target_chain == "bitcoin" or bool(
        config.alchemy_api_key or config.etherscan_api_key
    )
    used_simulated = bool(config.simulate and not has_live_creds)

    G, clusters = build_transaction_graph(root_addr, txs)
    peeling = detect_peeling_chains(txs)
    peeling_sources = {p["source"] for p in peeling}
    gnn_res = gnn_service.classify_graph(G, root_addr, peeling_sources)
    features = extract_withdrawal_features(txs)
    pred_res = withdrawal_predictor.predict(features, attributed_vasp=gnn_res["attributed_vasp"])
    cyto = export_cytoscape_json(G, clusters, root_addr)

    tot_vol = cyto["summary"]["total_volume_usd"]
    vasp_name = gnn_res["attributed_vasp"]
    risk_score: float | None = gnn_res.get("confidence")
    prov_mode: Literal["live", "simulated", "heuristic"] = (
        "simulated" if used_simulated else ("live" if gnn_res.get("mode") == "live" else "heuristic")
    )
    tier: Literal["high", "medium", "low", "unknown"] = (
        "unknown"
        if risk_score is None
        else ("high" if risk_score >= 0.75 else "medium" if risk_score >= 0.45 else "low")
    )

    now = datetime.now(UTC)
    case_uuid = UUID(case_id) if case_id else uuid4()
    verdict = (
        f"{'[SIMULATED] ' if used_simulated else ''}"
        f"Trace to {vasp_name} across {depth} hops (${tot_vol:,.2f} volume); "
        f"GNN={gnn_res['root_category']}, urgency={pred_res.freeze_urgency}."
    )
    ev = EvidenceObject(
        evidence_id=uuid4(),
        case_id=case_uuid,
        module_id="chaineye",
        created_at=now,
        created_by=config.officer_id,
        verdict=verdict,
        verdict_code="CHAINEYE_VASP_ATTRIBUTION",
        confidence=round(risk_score, 3) if risk_score is not None else None,
        confidence_tier=tier,
        payload={
            "root_address": root_addr,
            "chain": target_chain,
            "hops": depth,
            "simulated": used_simulated,
            "total_volume_usd": tot_vol,
            "cluster_count": len(clusters),
            "peeling_chains_detected": len(peeling),
            "gnn_classification": gnn_res,
            "withdrawal_prediction": {
                "predicted_window_utc": pred_res.predicted_window_utc,
                "confidence": pred_res.confidence,
                "freeze_urgency": pred_res.freeze_urgency,
                "mode": pred_res.mode,
            },
        },
        provenance=Provenance(
            mode=prov_mode,
            provider=f"chaineye.{'mock' if used_simulated else target_chain}",
            model_id=gnn_res.get("model_id", "vasp-registry-heuristic"),
            model_hash=gnn_res.get("model_hash", "none"),
            canonicalization_version=CANONICALIZATION_VERSION,
            tool_version="0.2.0",
        ),
        canonicalization_version=CANONICALIZATION_VERSION,
        artifacts=[
            Artifact(
                filename=f"chaineye_graph_{root_addr[:8]}.json",
                file_type="application/json",
                description="Cytoscape.js transaction subgraph",
            )
        ],
        submitted_by=config.officer_id,
        submitted_at=now,
    )
    ev_dict = ev.model_dump(mode="json")
    ev_dict["hash_sha256"] = canonical_sha256(ev_dict)
    return ev_dict

