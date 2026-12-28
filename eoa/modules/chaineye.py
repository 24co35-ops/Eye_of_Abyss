"""ChainEye in-process evidence module.

Performs cryptocurrency tracing, peeling chain clustering, GNN attribution, and withdrawal prediction.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

from eoa.core.interfaces import AnalysisError, EvidenceModule, ModuleInput, compute_canonical_evidence_hash
from shared.canonical import CANONICALIZATION_VERSION
from shared.provenance import Provenance
from shared.schemas import Artifact, EvidenceObject

logger = logging.getLogger("eoa.chaineye")


class ChainEyeModule:
    """In-process ChainEye cryptocurrency forensics module."""

    def __init__(self):
        self._ready = True

    @property
    def module_id(self) -> str:
        return "chaineye"

    @property
    def description(self) -> str:
        return "Multi-chain crypto forensics, clustering, and withdrawal prediction"

    async def is_ready(self) -> bool:
        return self._ready

    async def analyze(self, input_data: ModuleInput) -> EvidenceObject:
        """Run cryptocurrency graph forensics directly in-process."""
        wallet = (input_data.wallet_address or "").strip()
        tx_hash = (input_data.tx_hash or "").strip()

        if not wallet and not tx_hash:
            raise AnalysisError(self.module_id, "Missing required input (provide wallet_address or tx_hash)")

        try:
            from services.chaineye.attribution.vasp_registry import get_vasp_attribution
            from services.chaineye.gnn.inference import gnn_service
            from services.chaineye.graph.builder import build_transaction_graph, export_cytoscape_json
            from services.chaineye.graph.clustering import detect_peeling_chains
            from services.chaineye.graph.explorer import (
                detect_chain,
                fetch_address_transactions,
                generate_mock_trace_flow,
            )
            from services.chaineye.prediction.features import extract_withdrawal_features
            from services.chaineye.prediction.model import withdrawal_predictor
        except ImportError as exc:
            raise AnalysisError(self.module_id, f"Failed to import ChainEye components: {exc}", exc)

        root_addr = wallet or f"tx_{tx_hash[:16]}"
        chain = detect_chain(root_addr) if input_data.chain == "auto" else input_data.chain
        depth = input_data.depth or 3

        # 1. Fetch transactions (use allow_simulated=True only if metadata allows or offline demo)
        used_simulated = False
        allow_sim = bool(input_data.metadata.get("allow_simulated", True))
        try:
            txs = await fetch_address_transactions(root_addr, chain=chain, depth=depth, allow_simulated=allow_sim)
            has_live_creds = chain == "bitcoin" or bool(
                os.getenv("ALCHEMY_API_KEY", "").strip() or os.getenv("ETHERSCAN_API_KEY", "").strip()
            )
            used_simulated = bool(allow_sim and not has_live_creds)
        except Exception:
            if not allow_sim:
                raise
            txs = generate_mock_trace_flow(root_addr, chain=chain, depth=depth)
            used_simulated = True

        # 2. Build graph & clustering heuristics
        G, clusters = build_transaction_graph(root_addr, txs)
        peeling_chains = detect_peeling_chains(txs)
        peeling_sources = {p["source"] for p in peeling_chains}

        # 3. GNN classification
        gnn_result = gnn_service.classify_graph(G, root_addr, peeling_sources)

        # 4. XGBoost cashout withdrawal prediction
        features = extract_withdrawal_features(txs)
        pred_result = withdrawal_predictor.predict(features, attributed_vasp=gnn_result["attributed_vasp"])

        # 5. Export Cytoscape visualization artifact
        cytoscape_graph = export_cytoscape_json(G, clusters, root_addr)
        tot_vol = cytoscape_graph.get("summary", {}).get("total_volume_usd", 0.0)
        vasp_name = gnn_result["attributed_vasp"]
        risk_score = gnn_result.get("confidence")

        verdict_text = (
            f"Cryptocurrency trail traced to {vasp_name} across {depth} hops (${tot_vol:,.2f} total volume). "
            f"GNN classified as {gnn_result.get('root_category', 'UNKNOWN')} with {pred_result.freeze_urgency} cashout urgency."
        )

        tier: Literal["high", "medium", "low", "unknown"] = (
            "unknown" if risk_score is None
            else "high" if risk_score >= 0.75
            else "medium" if risk_score >= 0.45
            else "low"
        )

        # 6. Optional Neo4j graph sync (best-effort; zero failure if offline)
        try:
            from services.chaineye.graph.neo4j_client import neo4j_client
            # Non-blocking fire-and-forget sync
            loop = asyncio.get_event_loop()
            loop.run_in_executor(
                None,
                neo4j_client.sync_trace_graph,
                root_addr,
                txs,
                clusters,
                input_data.actor_id,
            )
        except Exception as exc:
            logger.debug(f"Optional Neo4j sync skipped: {exc}")

        now = datetime.now(timezone.utc)
        case_uuid = input_data.case_id or uuid4()

        payload = {
            "root_address": root_addr,
            "chain": chain,
            "hops": depth,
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

        artifacts = [
            Artifact(
                filename=f"chaineye_graph_{root_addr[:8]}.json",
                file_type="application/json",
                description="Cytoscape.js transaction subgraph with clustering labels and VASP attribution",
            )
        ]

        ev = EvidenceObject(
            evidence_id=uuid4(),
            case_id=case_uuid,
            module_id=self.module_id,
            created_at=now,
            created_by=input_data.officer_id,
            verdict=verdict_text,
            verdict_code="VASP_ATTRIBUTED",
            confidence=risk_score,
            confidence_tier=tier,
            payload=payload,
            provenance=Provenance(
                mode="simulated" if used_simulated else ("live" if gnn_result.get("mode") == "live" else "heuristic"),
                provider=f"chaineye.{'mock' if used_simulated else chain}",
                model_id=gnn_result.get("model_id", "vasp-registry-heuristic"),
                model_hash=gnn_result.get("model_hash", "none"),
                canonicalization_version=CANONICALIZATION_VERSION,
                tool_version="1.0.0",
            ),
            canonicalization_version=CANONICALIZATION_VERSION,
            artifacts=artifacts,
            submitted_by=input_data.officer_id,
            submitted_at=now,
        )

        ev_dict = ev.model_dump(mode="json")
        ev.hash_sha256 = compute_canonical_evidence_hash(ev_dict)
        return ev

