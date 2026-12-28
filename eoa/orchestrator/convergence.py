"""In-process cross-module convergence calculation for standalone EOA runs."""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger("eoa.convergence")


def _jaccard(a: list[int], b: list[int]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb)


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm = (sum(x**2 for x in a) ** 0.5) * (sum(y**2 for y in b) ** 0.5)
    return dot / norm if norm else 0.0


def _optional_neo4j_link(wallet: Optional[str], handle: Optional[str]) -> Optional[str]:
    """Query Neo4j only if NEO4J_URI and NEO4J_PASSWORD are explicitly configured."""
    uri = os.getenv("NEO4J_URI", "").strip()
    pwd = os.getenv("NEO4J_PASSWORD", "").strip()
    if not uri or not pwd or (not wallet and not handle):
        return None
    user = os.getenv("NEO4J_USER", "neo4j")
    try:
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(uri, auth=(user, pwd), connection_timeout=1.0)
        with driver.session() as session:
            if wallet and handle:
                rec = session.run(
                    "MATCH (w:Wallet {address: $wallet})<-[:OWNS]-(a:Actor)-[:USES]->(h:Handle {name: $handle}) "
                    "RETURN a.id AS actor_id LIMIT 1",
                    wallet=wallet.lower(),
                    handle=handle,
                ).single()
            elif wallet:
                rec = session.run(
                    "MATCH (w:Wallet {address: $wallet})<-[:OWNS]-(a:Actor) RETURN a.id AS actor_id LIMIT 1",
                    wallet=wallet.lower(),
                ).single()
            else:
                rec = session.run(
                    "MATCH (h:Handle {name: $handle})<-[:USES]-(a:Actor) RETURN a.id AS actor_id LIMIT 1",
                    handle=handle,
                ).single()
        driver.close()
        return str(rec["actor_id"]) if rec else None
    except Exception as exc:
        logger.debug("Optional Neo4j convergence query skipped: %s", exc)
        return None


def compute_signals(evidence_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute CrossModuleSignals across evidence payloads from concurrent modules."""
    all_hours: list[list[int]] = []
    wallet: Optional[str] = None
    handle: Optional[str] = None

    for ev in evidence_list:
        p = ev.get("payload", {}) or {}
        hours = p.get("active_hours") or (p.get("temporal_profile") or {}).get("active_hours")
        if hours:
            all_hours.append([int(h) for h in hours])

        if not wallet:
            wallet = p.get("wallet_address") or p.get("root_address") or p.get("top_wallet")
        if not handle:
            handle = (p.get("top_match") or {}).get("handle") or p.get("handle")

    if len(all_hours) >= 2:
        timezone_match: Optional[float] = round(_jaccard(all_hours[0], all_hours[1]), 4)
    elif len(all_hours) == 1:
        timezone_match = 0.5
    else:
        timezone_match = None

    def _to_hist(hours: list[int]) -> list[float]:
        hist = [0.0] * 24
        for hr in hours:
            if 0 <= hr < 24:
                hist[hr] += 1.0
        return hist

    if len(all_hours) >= 2:
        activity_overlap: Optional[float] = round(_cosine(_to_hist(all_hours[0]), _to_hist(all_hours[1])), 4)
    else:
        activity_overlap = None

    actor_graph_link = _optional_neo4j_link(wallet, handle)
    if not actor_graph_link and wallet:
        actor_graph_link = f"wallet_{wallet}"

    scores = [s for s in (timezone_match, activity_overlap) if s is not None]
    graph_bonus = 0.05 if actor_graph_link else 0.0
    convergence_confidence = round((sum(scores) / len(scores) + graph_bonus) if scores else 0.0, 4)
    convergence_confidence = min(convergence_confidence, 1.0)

    return {
        "timezone_match": timezone_match,
        "activity_overlap": activity_overlap,
        "actor_graph_link": actor_graph_link,
        "convergence_confidence": convergence_confidence,
    }

