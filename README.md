# Eye of Abyss

Eye of Abyss is a self-hosted cybercrime forensics workstation and command-line toolkit (`eob`). It investigates audio deepfakes, stylometric text attribution, and blockchain transaction graphs, records canonical SHA-256 hashes under versioned serialization (`evidence-v1`), exports verifiable ZIP case bundles and PDFs, and optionally anchors evidence hashes to an EVM `EvidenceRegistry` contract and IPFS.

## Provenance and Honesty Contract

Every `EvidenceObject` returned by an API endpoint or CLI command carries an explicit `provenance` block (`mode`, `provider`, `model_id`, `model_hash`, `canonicalization_version`, `tool_version`) and computes its canonical SHA-256 hash using one function (`eob.core.canonical.canonical_sha256`, re-exported by `shared.canonical`).

- `live`: Real upstream provider response or verified ML model checkpoint loaded with recorded SHA-256 `model_hash`. Anchoring is labeled verified only after `EvidenceRegistry.verify()` confirms an actual transaction hash from a reachable RPC.
- `heuristic`: Deterministic rule-based or uncheckpointed screening. In heuristic mode, `confidence` is `null` and `confidence_tier` is `"unknown"`.
- `simulated`: Offline mock trace data generated only when the caller explicitly passes `allow_simulated=true` (API) or `--simulate` (CLI). Simulated runs never populate `chain_anchor`, `anchor_tx_hashes`, or Neo4j graphs, and trigger a visible `"SIMULATED DATA — NOT EVIDENCE"` banner in exports and the web UI.

If a required blockchain explorer, RPC endpoint, or pinning provider is unavailable or unconfigured, requests fail closed (`HTTP 503` on API endpoints, exit code `4` on `eob`) rather than falling back to fabricated hashes or stub results.

## Heuristic vs. Trained Components

| Component | Default Runtime Mode | With Configured Checkpoint | Notes |
| --- | --- | --- | --- |
| VoiceGuard Audio Screening | `heuristic` (`confidence: null`) | `live` when `VOICEGUARD_SPOOF_MODEL` or `VOICEGUARD_ECAPA_WEIGHTS` loads | Without checkpoints, uses deterministic spectral flatness and rolloff screening. Random HF heads and uncalibrated norm hacks are removed. |
| ShadowTrace Stylometry | `heuristic` (`confidence: null`) | Cosine k-NN stays heuristic unless paired with a calibrated verifier | Fixed 653-dim feature vector (`lexical=4`, `syntactic=4`, `punct=5`, `char-ngram=256`, `bert=384` zero-padded when `SHADOWTRACE_LOAD_BERT` is unset). Deterministic across `PYTHONHASHSEED`. |
| ChainEye GNN Classifier | `heuristic` (`root_category: "unknown"`, `confidence: null`) | `live` when `CHAIN_EYE_GNN_WEIGHTS` loads | VASP registry address lookup remains active as labeled metadata without fabricating GNN confidence scores. |
| ChainEye Withdrawal Timing | `heuristic` (`freeze_urgency: "UNKNOWN"`, `confidence: null`) | `live` after training on labeled samples (`POST /predict/train`) | Uncalibrated heuristic time windows never invent urgency labels or confidence percentages. |
| Case Engine Convergence | Signal-only | Computes Jaccard/cosine overlap from available timestamps + real Neo4j actor matches | Missing inputs stay `null` and are listed in `inputs_available` with no synthetic `wallet_` links. |

## What Is Simulated

Simulated outputs exist solely for offline demos and integration drills when explicitly requested:

1. Passing `--simulate` to `eob chain trace` or `allow_simulated: true` to ChainEye `/trace/wallet` or `/graph/{id}` generates deterministic mock EVM hop sequences tagged with `provenance.mode = "simulated"` and `"simulated": true`.
2. Setting `NEXT_PUBLIC_DEMO=1` in the Next.js frontend reveals static demonstration data under a permanent `"SIMULATED DATA — NOT EVIDENCE"` banner. When unset (default), the UI fails cleanly on unreachable backends rather than substituting fabricated hashes or mock evidence.
3. Synthetic training corpus profiles (`data-pipeline` and `services/shadowtrace/corpus.py`) represent synthetic personas (`"data_source": "synthetic"`), not real criminal threat intelligence.

## Architecture and Ports

| Service | Default Port | Role |
| --- | --- | --- |
| Case Engine | `8000` | Case state machine, JWT auth, PDF & ZIP bundle export/import, Alembic DB (`Postgres`/`SQLite`), Celery + EVM anchoring |
| VoiceGuard | `8001` | Audio upload screening, bounded streaming WebSocket, spectral/spoof inference |
| ShadowTrace | `8002` | 653-dim stylometric fingerprinting, temporal activity histograms, NetworkX actor graph |
| ChainEye | `8003` | Multi-chain tx explorer (Blockstream, Etherscan, Alchemy), clustering, GraphSAGE/withdrawal predictors |
| Frontend | `3000` | Next.js workstation UI (hidden behind Nginx in production compose) |
| Nginx | `80` / `443` | Reverse proxy (`/health/{cases,voice,shadow,chain}` and web ingress) |

## Standalone CLI (`eob`)

Install the Python package cleanly into your active environment:

```bash
pip install -e .
eob doctor --json
eob init
```

Example offline case workflow:

```bash
CASE_ID=$(eob case new --type "Crypto Fraud" --json | python -c "import sys,json; print(json.load(sys.stdin)['case_id'])")
eob --offline audio analyze call.wav --case-id "$CASE_ID" --json
eob --offline text attribute note.txt --case-id "$CASE_ID" --json
eob case converge "$CASE_ID" --json
eob case verify "$CASE_ID" --json
eob bundle export "$CASE_ID" -o case.zip
eob bundle verify case.zip --json
```

See [docs/PERF.md](docs/PERF.md) for measured cold-start timings and 60-second WAV memory usage, and [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) for the security threat model.

### CLI Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Unexpected internal error |
| `2` | Usage or validation error (for example, invalid state transition) |
| `3` | Case, file, or evidence record not found |
| `4` | Upstream provider, RPC, or anchoring key unavailable |
| `5` | Canonical hash or bundle checksum integrity verification failed |

## Development and Testing

1. Configure `.env` from `.env.example` (required secrets: `JWT_SECRET`, `JWT_REFRESH_SECRET`, `POSTGRES_PASSWORD`, `NEO4J_PASSWORD`).
2. Apply database schema via Alembic (`alembic upgrade head` inside `services/case-engine`).
3. Run tests and static checks:

```bash
pytest -q
ruff check eob shared services/case-engine services/voiceguard services/shadowtrace services/chaineye
cd contracts && npx hardhat test
cd ../frontend && npx tsc --noEmit
```

4. Start containerized services with `docker compose -f infrastructure/docker-compose.yml up --build` (or `infrastructure/docker-compose.prod.yml` for hardened read-only production deployment).
