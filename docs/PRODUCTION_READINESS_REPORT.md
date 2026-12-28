# Eye of Abyss production readiness report

Repository: `https://github.com/24co35-ops/Eye_of_Abyss.git`
Baseline commits on `main`: `66e930b` -> `e716fee` (webhooks) -> `e98a22d` (prod ops) -> `aed04a1` (contracts) -> `2674a24` (ML manifests)

## Executive verdict

Eye of Abyss is ready for controlled pilot deployments and investigator workstation use in heuristic and offline modes, including the standalone `eob` CLI. Live container orchestration, live EVM anchoring, and live ML classification remain blocked until staging runtime dependencies are provided: a running Docker daemon to build and boot `infrastructure/docker-compose.prod.yml`, real Polygon/Pinata credentials, signed trained ML checkpoints, and a remote GitHub Actions CI run.

## Scorecard by production domain

| Domain | Status | Implemented controls and evidence | Remaining operational prerequisite |
| --- | --- | --- | --- |
| Forensic honesty and provenance | Ready | Every evidence record carries `Provenance` (`live`, `simulated`, or `heuristic`) and canonicalizes through `eob/core/canonical.py` (`evidence-v1`). ChainEye and anchoring fail closed (`HTTP 503`, CLI exit `4`) unless `allow_simulated=true` or `--simulate` is set. | Supply live `POLYGON_RPC_URL`, `EVIDENCE_REGISTRY_ADDRESS`, relayer key, `ALCHEMY_API_KEY`, and `PINATA_JWT`. |
| Authentication and fail-fast startup | Ready | `shared/auth.py` enforces JWT and fail-closed Redis revocation across all four services. When `ENVIRONMENT=production`, `validate_production_config()` fails startup unless `REDIS_URL`, distinct 32+ char `JWT_SECRET`/`JWT_REFRESH_SECRET`, `INVITE_TOKEN`, explicit `CORS_ORIGINS`, and valid `TRUSTED_PROXY_CIDRS` are present. | Populate secrets in `.env` from `.env.production.example`. |
| Durable webhooks and SSRF | Ready | `trigger_webhook_event()` queues `tasks.deliver_webhook` in Celery with exponential backoff, max retries, pre-delivery `shared/net_guard.py` SSRF checks, HMAC-SHA256 signatures, and Redis/bounded-store DLQ (`GET /webhooks/dlq`). Production fails closed if `REDIS_URL` is absent. | Configure `ALLOWED_WEBHOOK_DOMAINS` and run `case-engine-worker` against Redis. |
| Observability and alerts | Configured | All four services expose `/metrics` JSON telemetry and `X-Request-ID` tracing. Prometheus scrape targets and alert rules (`EOBServiceDown`, `EOBElevated5xxRate`, `EOBRedisDisconnected`, `EOBRateLimit429Surge`) live in `infrastructure/monitoring/`. | Attach a running Prometheus server and Alertmanager instance. |
| Resource bounds and concurrency | Ready | `BoundedTTLStore` caps TTL, entry count, and memory bytes across service caches. VoiceGuard streams uploads through `SpooledTemporaryFile`, drops raw audio after inference, enforces per-user quotas (`429`), and caps WebSocket stream bytes/time. | Tune worker count and timeout env vars on staging hardware. |
| ML honesty and checkpoints | Verified heuristic fallback | `shared/checkpoints.py` enforces `.manifest.json` SHA-256 verification before loading `VOICEGUARD_SPOOF_MODEL`, `VOICEGUARD_ECAPA_WEIGHTS`, or `CHAIN_EYE_GNN_WEIGHTS`. Missing, unsigned, or tampered weights fall back to heuristic mode (`confidence: null`). `data-pipeline/eval_harness.py` computes EER, macro-F1, and MAE. | Train and sign model checkpoints with holdout metrics on GPU. |
| Smart contracts and E2E runbook | Ready | `contracts/scripts/deploy.ts` deploys `EvidenceRegistry.sol`, optionally authorizes `RELAYER_ADDRESS` via `setRelayer()`, and validates `verify()`. `scripts/verify_anchor_e2e.py` checks Web3/Pinata credentials fail-closed before staging runs. | Deploy contract to target network and run `python scripts/verify_anchor_e2e.py --live`. |
| Packaging, CLI, and staging smoke | Ready | `eob` installs cleanly (`266.8 ms` help cold start), `scripts/staging_smoke_test.ps1` verifies Docker availability, non-exposure of `db_tier` ports, Nginx `/health/*` probes, and Alembic state. | Run `.\scripts\staging_smoke_test.ps1` on a host with Docker active. |

## Codebase graph summary

Static AST extraction in `graphify-out/GRAPH_REPORT.md` mapped 228 files (`2,079` nodes, `5,264` edges, `125` communities; 94% extracted edges). Top degree hubs are `EvidenceObject` (59), `Role` (54), `Provenance` (50), `CriminalActorProfile` (35), and `ModuleInput` (34). Interactive architecture diagrams live at [docs/eob-production-architecture.html](eob-production-architecture.html).

## Verified local checks (up to commit `2674a24`)

1. Pytest + Coverage (`pytest --cov=eob --cov=shared --cov-report=term-missing -q`): **161 passed** in `97.51 s`, **74% coverage** (`2,421` statements, `632` missed).
2. Ruff linter (`ruff check --select E4,E7,F,B023,PLW0602 eob shared data-pipeline services/voiceguard/inference/model.py services/chaineye/gnn/inference.py` and `scripts/verify_anchor_e2e.py`): exited `0`.
3. Mypy typecheck (`mypy eob/core shared/canonical.py shared/provenance.py shared/bounded_store.py shared/observability.py shared/case_transfer.py shared/abi.py --ignore-missing-imports`): `Success: no issues found in 16 source files`.
4. Hardhat test and deploy dry-run (`cd contracts && npx hardhat test && npx hardhat run scripts/deploy.ts`): `EvidenceRegistry` passed (`1 passing` in `1,116 ms`), local EVM deploy sanity check passed.
5. Frontend typecheck (`cd frontend && npx tsc --noEmit`): exited `0`.
6. Compose validation (`docker compose -f infrastructure/docker-compose.yml config --quiet` and `docker compose --env-file .env.production.example -f infrastructure/docker-compose.prod.yml config --quiet`): exited `0`. Note that bare `docker compose -f infrastructure/docker-compose.prod.yml config --quiet` intentionally fails when required secrets are absent from `.env`.
7. Staging smoke script dry-run (`.\scripts\staging_smoke_test.ps1`): exited `4` with `[BLOCKED] Docker daemon is not running on this host`.

## Still awaiting external runtime

1. **Docker daemon runtime**: Building images and running live Compose `/health/{cases,voice,shadow,chain}` and `/ready` checks in `.\scripts\staging_smoke_test.ps1`.
2. **External credentials**: Real `POLYGON_RPC_URL`, deployed `EVIDENCE_REGISTRY_ADDRESS`, funded relayer key, `PINATA_JWT`, and TLS certificates for `scripts/verify_anchor_e2e.py --live`.
3. **Model training and GPU benchmarking**: Training, signing `.manifest.json` files, and running `data-pipeline/eval_harness.py` on labeled spoof, authorship, and blockchain holdout sets.
4. **GitHub Actions CI**: Running all six workflows (`security-audit` including Gitleaks, `lint-and-typecheck`, `test-python`, `test-contracts`, `build-frontend`, `docker-build`) remotely on `main`.
