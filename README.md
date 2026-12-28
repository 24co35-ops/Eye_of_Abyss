# Eye of Abyss

**Pilot-ready offline and heuristic cybercrime forensics workstation (`eob` CLI + FastAPI microservices).**

Eye of Abyss investigates audio deepfakes (`voiceguard`), stylometric text attribution (`shadowtrace`), and blockchain transaction graphs (`chaineye`), converges case evidence in `case-engine`, canonicalizes payloads with SHA-256 (`evidence-v1`), exports verifiable ZIP case bundles and PDFs, and optionally anchors hashes to an EVM `EvidenceRegistry` contract and IPFS.

> **Status:** Ready for controlled pilot deployments and offline investigator workstation use. Live ML classification requires signed trained checkpoints; live blockchain anchoring and explorer tracing are gated behind configured credentials (`HTTP 503` / CLI exit `4` when unavailable).

---

## Architecture at a Glance

Four FastAPI domain services (`case-engine`, `voiceguard`, `shadowtrace`, `chaineye`) sit behind Nginx alongside a Next.js workstation UI, sharing canonical serialization (`eob.core.canonical`), provenance metadata (`shared.provenance`), JWT/Redis revocation auth (`shared.auth`), and bounded resource caches (`shared.bounded_store`). For offline or air-gapped investigations, the `eob` CLI runs the shared core directly against local SQLite without Docker, Redis, or Neo4j.

- Interactive diagrams: [docs/eob-production-architecture.html](docs/eob-production-architecture.html)
- Production scorecard and verified check ledger: [docs/PRODUCTION_READINESS_REPORT.md](docs/PRODUCTION_READINESS_REPORT.md)

| Service | Default Port | Responsibility |
| --- | --- | --- |
| `case-engine` | `8000` | Case state machine, JWT auth, Alembic DB (`Postgres`/`SQLite`), Celery webhook/anchor tasks, PDF & ZIP bundle export/import |
| `voiceguard` | `8001` | Streaming audio screening, bounded WebSocket analysis, signed checkpoint or heuristic spoof inference |
| `shadowtrace` | `8002` | Deterministic 653-dim stylometric fingerprinting, temporal activity histograms, NetworkX actor graph |
| `chaineye` | `8003` | Multi-chain tx explorer (Blockstream, Etherscan, Alchemy), clustering, GraphSAGE/withdrawal timing predictors |
| `frontend` | `3000` | Next.js workstation UI (hidden behind Nginx in production compose) |
| `nginx` | `80` / `443` | Reverse proxy (`/health/{cases,voice,shadow,chain}` and web ingress) |

---

## Repository Layout

```text
.
├── .github/workflows/          # Blocking CI (pytest, ruff, mypy, hardhat, tsc, docker, gitleaks)
├── contracts/                  # EvidenceRegistry.sol, Hardhat tests, and deploy.ts
├── data-pipeline/              # Synthetic corpus builders and eval_harness.py (EER/macro-F1/MAE)
├── docs/                       # Architecture diagrams, threat model, perf measurements, readiness report
├── eoa/                        # Legacy orchestration package preserved for compatibility
├── eob/                        # Standalone offline CLI (`eob.cli`) and shared pure-Python core (`eob.core`)
├── frontend/                   # Next.js App Router investigation dashboard
├── infrastructure/             # Dev & hardened prod Docker Compose, Nginx, TLS certs, Prometheus alerts
├── scripts/                    # Seeding, staging smoke checks, E2E anchor dry-run verification
├── services/                   # FastAPI services: case-engine, voiceguard, shadowtrace, chaineye
├── shared/                     # Auth, canonical wrapper, provenance, bounded stores, webhooks, checkpoints
├── tests/                      # Unit, invariant, resource-bound, contract, and CLI test suite
├── .editorconfig
├── .env.example
├── .env.production.example
├── docker-compose.yml          # Convenience include -> infrastructure/docker-compose.yml
├── Makefile
├── pyproject.toml              # Package metadata and `eob` entrypoint
├── pytest.ini
└── SECURITY.md
```

---

## Quickstart

### 1. Standalone Offline CLI (`eob`)

```bash
python -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e .
eob doctor --json
eob init
```

Run a complete offline case and bundle verification round-trip without Docker or external APIs:

```bash
CASE_ID=$(eob case new --type "Crypto Fraud" --json | python -c "import sys,json; print(json.load(sys.stdin)['case_id'])")
eob --offline audio analyze sample.wav --case-id "$CASE_ID" --json
eob --offline text attribute note.txt --case-id "$CASE_ID" --json
eob case converge "$CASE_ID" --json
eob case verify "$CASE_ID" --json
eob bundle export "$CASE_ID" -o case.zip
eob bundle verify case.zip --json
```

### 2. Full Stack via Docker Compose

Development stack (Postgres, Neo4j, Redis, MinIO, Celery worker, four FastAPI services, Next.js frontend, Nginx):

```bash
cp .env.example .env
# Edit .env to set non-empty JWT_SECRET, JWT_REFRESH_SECRET, POSTGRES_PASSWORD, NEO4J_PASSWORD
docker compose -f infrastructure/docker-compose.yml up --build
```

Hardened production profile (non-root read-only containers, dropped capabilities, internal DB tier, fail-fast secret checks):

```bash
cp .env.production.example .env
# Populate all required secrets and TLS certs as documented in .env.production.example
docker compose -f infrastructure/docker-compose.prod.yml up --build -d
```

On Windows hosts with Docker Desktop running, validate health probes and DB tier isolation with:

```powershell
.\scripts\staging_smoke_test.ps1
```

### 3. Running Tests and Static Checks

```bash
pytest -q
ruff check --select E4,E7,F,B023,PLW0602 eob shared services/case-engine services/voiceguard services/shadowtrace services/chaineye data-pipeline scripts
mypy eob/core shared/canonical.py shared/provenance.py shared/bounded_store.py shared/observability.py shared/case_transfer.py shared/abi.py --ignore-missing-imports
cd contracts && npx hardhat test
cd ../frontend && npx tsc --noEmit
```

---

## Provenance and Honesty Contract

Every `EvidenceObject` emitted by an API route or CLI command includes a `provenance` object (`mode`, `provider`, `model_id`, `model_hash`, `canonicalization_version`, `tool_version`) and computes one canonical SHA-256 hash through `eob.core.canonical.canonical_sha256` (re-exported by `shared.canonical`):

- `live`: Upstream blockchain/API provider response or SHA-256 verified model checkpoint (`shared/checkpoints.py`). Anchoring is marked verified only when `EvidenceRegistry.verify()` confirms a real transaction hash returned by a reachable RPC.
- `heuristic`: Deterministic rule-based or uncheckpointed screening. In heuristic mode, `confidence` is `null` and `confidence_tier` is `"unknown"`.
- `simulated`: Offline mock trace generated only when the caller explicitly passes `allow_simulated=true` (API) or `--simulate` (CLI). Simulated results never write to `chain_anchor`, `anchor_tx_hashes`, or Neo4j, and add a `"SIMULATED DATA — NOT EVIDENCE"` banner across UI and PDF exports.

| Component | Default Mode | With Configured Checkpoint | Notes |
| --- | --- | --- | --- |
| VoiceGuard Audio Screening | `heuristic` (`confidence: null`) | `live` (`VOICEGUARD_SPOOF_MODEL` or `VOICEGUARD_ECAPA_WEIGHTS`) | Deterministic spectral flatness and rolloff screening; uncalibrated heads removed |
| ShadowTrace Stylometry | `heuristic` (`confidence: null`) | Heuristic cosine k-NN unless paired with calibrated verifier | Fixed 653-dim feature vector; deterministic across `PYTHONHASHSEED` |
| ChainEye GNN Classifier | `heuristic` (`root_category: "unknown"`, `confidence: null`) | `live` (`CHAIN_EYE_GNN_WEIGHTS`) | VASP address registry returns labeled metadata without fabricated GNN scores |
| ChainEye Withdrawal Timing | `heuristic` (`freeze_urgency: "UNKNOWN"`, `confidence: null`) | `live` after `POST /predict/train` | Missing/untrained weights never fabricate urgency labels or percentages |
| Case Engine Convergence | Signal-only | Computes overlap from real timestamps and Neo4j actor matches | Missing inputs stay `null` and are listed in `inputs_available` |

### What Is Simulated

1. Passing `--simulate` to `eob chain trace` or `allow_simulated: true` to ChainEye `/trace/wallet` or `/graph/{id}` returns deterministic mock EVM hops marked `provenance.mode = "simulated"` and `"simulated": true`.
2. Setting `NEXT_PUBLIC_DEMO=1` enables static demonstration UI records under a permanent `"SIMULATED DATA — NOT EVIDENCE"` banner. When unset (default), the UI surfaces real HTTP errors instead of fake hashes or responses.
3. Datasets in `data-pipeline/` and `services/shadowtrace/corpus.py` are synthetic profiles labeled `"data_source": "synthetic"`.

### CLI Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Unexpected internal error |
| `2` | Usage or state-transition validation error |
| `3` | Case, file, or evidence record not found |
| `4` | Upstream provider, RPC, or anchoring credential unavailable |
| `5` | Canonical hash or bundle checksum verification failed |

---

## Documentation Index

| Document | Purpose |
| --- | --- |
| [docs/PRODUCTION_READINESS_REPORT.md](docs/PRODUCTION_READINESS_REPORT.md) | Domain readiness scorecard, local check results, and remote deployment prerequisites |
| [docs/PERF.md](docs/PERF.md) | Measured `eob` cold-start timings, 60-second WAV peak RSS, and test baseline |
| [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) | STRIDE threat model (ZIP import bounds, SSRF guards, provider spoofing, RBAC) |
| [docs/EVIDENCE_CONTRACT.md](docs/EVIDENCE_CONTRACT.md) | Canonical `evidence-v1` hashing and bundle schema contract |
| [.env.production.example](.env.production.example) | Required production secrets, TLS paths, and secret generation commands |
| [scripts/staging_smoke_test.ps1](scripts/staging_smoke_test.ps1) | Automated production Compose health, Alembic, and DB port-isolation probe |
| [SECURITY.md](SECURITY.md) | Vulnerability disclosure policy and security hardening notes |
