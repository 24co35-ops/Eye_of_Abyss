"""
GNN Inference Pipeline for GraphSAGE on Elliptic-style cryptocurrency forensics graphs.
Extracts 16-dim node features, builds adjacency matrices, and executes classification.
"""

from __future__ import annotations

import math
import os
from typing import Any

import networkx as nx

from services.chaineye.attribution.vasp_registry import get_vasp_attribution
from services.chaineye.gnn.model import HAS_TORCH, GraphSAGEClassifier

if HAS_TORCH:
    import torch


def extract_node_features_16dim(
    G: nx.DiGraph, root_address: str, peeling_sources: set[str]
) -> tuple[list[str], list[list[float]], list[list[float]]]:
    """
    Extracts 16-dimensional standardized Elliptic-style node features and builds adjacency matrix.
    Returns:
      node_ids: list of node addresses
      feature_matrix: (N, 16)
      adj_matrix: (N, N)
    """
    node_ids = list(G.nodes())
    node_idx = {nid: i for i, nid in enumerate(node_ids)}
    n = len(node_ids)

    # Pre-calculate graph metrics
    try:
        pagerank = nx.pagerank(G, alpha=0.85)
    except Exception:
        pagerank = {nid: 1.0 / max(1, n) for nid in node_ids}

    try:
        clustering = nx.clustering(G.to_undirected())
    except Exception:
        clustering = {nid: 0.0 for nid in node_ids}

    features = []
    for nid in node_ids:
        data = G.nodes[nid]
        in_deg = G.in_degree(nid)
        out_deg = G.out_degree(nid)
        in_vol = float(data.get("inflow_usd", 0.0))
        out_vol = float(data.get("outflow_usd", 0.0))
        tx_cnt = int(data.get("tx_count", in_deg + out_deg))

        # Check neighbors for mixers or VASPs
        mixer_neighbor = 0.0
        vasp_neighbor = 0.0
        for succ in G.successors(nid):
            vasp_info = get_vasp_attribution(succ)
            if vasp_info:
                if vasp_info.category == "mixer":
                    mixer_neighbor = 1.0
                elif vasp_info.is_vasp:
                    vasp_neighbor = 1.0

        for pred in G.predecessors(nid):
            vasp_info = get_vasp_attribution(pred)
            if vasp_info:
                if vasp_info.category == "mixer":
                    mixer_neighbor = 1.0
                elif vasp_info.is_vasp:
                    vasp_neighbor = 1.0

        is_root = 1.0 if nid.lower() == root_address.lower() else 0.0
        peel_flag = 1.0 if nid in peeling_sources else 0.0

        avg_size = (in_vol + out_vol) / max(1, tx_cnt)
        max_size = max(in_vol, out_vol)
        in_out_ratio = in_vol / (out_vol + 1.0)

        # 16-dim feature vector
        vec = [
            float(in_deg),
            float(out_deg),
            math.log1p(in_vol),
            math.log1p(out_vol),
            in_out_ratio,
            float(tx_cnt),
            math.log1p(avg_size),
            math.log1p(max_size),
            is_root,
            peel_flag,
            mixer_neighbor,
            vasp_neighbor,
            float(clustering.get(nid, 0.0)),
            float(pagerank.get(nid, 0.0) * 10.0),
            12.0,  # default lifespan proxy (hours)
            float(tx_cnt) / 13.0,  # velocity proxy
        ]
        features.append(vec)

    # Build adjacency matrix
    adj = [[0.0] * n for _ in range(n)]
    for u, v in G.edges():
        if u in node_idx and v in node_idx:
            i, j = node_idx[u], node_idx[v]
            adj[i][j] = 1.0
            adj[j][i] = 1.0  # Undirected message passing

    # Add self-loops
    for i in range(n):
        adj[i][i] = 1.0

    return node_ids, features, adj


class GNNInferenceService:
    """Wrapper providing checkpointed model loading and honest heuristic fallback."""

    def __init__(self, weights_path: str | None = None):
        self.model = None
        self.checkpoint_loaded = False
        self.model_hash = "none"
        self.model_id = "vasp-registry-heuristic"
        resolved = weights_path or os.getenv("CHAIN_EYE_GNN_WEIGHTS", "").strip()
        if HAS_TORCH and resolved:
            from shared.checkpoints import verify_checkpoint

            ver = verify_checkpoint(resolved)
            if ver.ok:
                try:
                    model = GraphSAGEClassifier(in_dim=16, hidden_dim=64, embed_dim=32)
                    state = torch.load(resolved, map_location="cpu", weights_only=True)
                    model.load_state_dict(state)
                    model.eval()
                    self.model = model
                    self.checkpoint_loaded = True
                    self.model_hash = ver.model_hash
                    self.model_id = (ver.manifest or {}).get("model_id", "graphsage-elliptic-v1")
                except Exception:
                    self.model = None
                    self.checkpoint_loaded = False

    def classify_graph(
        self, G: nx.DiGraph, root_address: str, peeling_sources: set[str] | None = None
    ) -> dict[str, Any]:
        """Classify nodes using loaded checkpoint, or heuristic registry lookup without fabricated confidence."""
        peeling = peeling_sources or set()
        node_ids, feats, adj = extract_node_features_16dim(G, root_address, peeling)

        if not node_ids:
            return {
                "mode": "live" if self.checkpoint_loaded else "heuristic",
                "model_id": self.model_id,
                "model_hash": self.model_hash,
                "root_category": "unknown",
                "confidence": None,
                "attributed_vasp": "Unknown",
                "vasp_confidence": None,
                "node_predictions": {},
            }

        node_preds: dict[str, Any] = {}
        root_cat = "unknown"
        root_conf: float | None = None
        top_vasp = "Unknown"
        top_vasp_conf: float | None = None

        if HAS_TORCH and self.checkpoint_loaded and self.model is not None:
            with torch.no_grad():
                x_tensor = torch.tensor(feats, dtype=torch.float32)
                adj_tensor = torch.tensor(adj, dtype=torch.float32)
                cat_probs, vasp_probs, _ = self.model(x_tensor, adj_tensor)

                for i, nid in enumerate(node_ids):
                    known = get_vasp_attribution(nid)
                    if known:
                        c_name = known.category
                        c_conf: float | None = 1.0
                        v_name = known.name
                        v_conf: float | None = 1.0
                    else:
                        cat_idx = int(torch.argmax(cat_probs[i]).item())
                        c_name = GraphSAGEClassifier.CATEGORIES[cat_idx]
                        c_conf = round(float(cat_probs[i][cat_idx].item()), 3)

                        vasp_idx = int(torch.argmax(vasp_probs[i]).item())
                        v_name = GraphSAGEClassifier.VASPS[vasp_idx]
                        v_conf = round(float(vasp_probs[i][vasp_idx].item()), 3)

                    node_preds[nid] = {
                        "category": c_name,
                        "confidence": c_conf,
                        "vasp": v_name,
                        "vasp_confidence": v_conf,
                    }

                    if nid.lower() == root_address.lower():
                        root_cat = c_name
                        root_conf = c_conf
                        top_vasp = v_name
                        top_vasp_conf = v_conf

            for pred in node_preds.values():
                vc = pred.get("vasp_confidence")
                if pred["vasp"] != "Unknown" and vc is not None and (top_vasp_conf is None or vc > top_vasp_conf):
                    top_vasp = pred["vasp"]
                    top_vasp_conf = vc

            return {
                "mode": "live",
                "model_id": self.model_id,
                "model_hash": self.model_hash,
                "root_category": root_cat,
                "confidence": round(root_conf, 3) if root_conf is not None else None,
                "attributed_vasp": top_vasp,
                "vasp_confidence": round(top_vasp_conf, 3) if top_vasp_conf is not None else None,
                "node_predictions": node_preds,
            }

        # No trained GNN checkpoint loaded: heuristic/exact-registry lookup only, no confidence score
        for nid in node_ids:
            known = get_vasp_attribution(nid)
            if known:
                c_name = known.category
                v_name = known.name
            else:
                c_name = "unknown"
                v_name = "Unknown"

            node_preds[nid] = {
                "category": c_name,
                "confidence": None,
                "vasp": v_name,
                "vasp_confidence": None,
                "peeling_suspect": nid in peeling,
            }

            if nid.lower() == root_address.lower():
                root_cat = c_name
                top_vasp = v_name

        if top_vasp == "Unknown":
            for pred in node_preds.values():
                if pred["vasp"] != "Unknown":
                    top_vasp = pred["vasp"]
                    break

        return {
            "mode": "heuristic",
            "model_id": self.model_id,
            "model_hash": "none",
            "root_category": root_cat,
            "confidence": None,
            "attributed_vasp": top_vasp,
            "vasp_confidence": None,
            "node_predictions": node_preds,
        }


# Global singleton
gnn_service = GNNInferenceService()
