# Eye of Abyss Threat Model (STRIDE)

This document summarizes key trust boundaries, threat classes (Spoofing, Tampering, Repudiation, Information Disclosure, Denial of Service, Elevation of Privilege), and enforced mitigations across the Eye of Abyss platform and `eob` CLI.

## Trust Boundaries

1. **Public / Investigator Ingress** -> Nginx -> FastAPI microservices (`case-engine`, `voiceguard`, `shadowtrace`, `chaineye`) via bearer JWT and WebSocket pre-accept auth.
2. **Service Runtime** -> Persistent stores (PostgreSQL/SQLite, Redis, Neo4j, MinIO) on isolated internal networks (`db_tier`).
3. **Outbound Integrations** -> User-registered webhook destinations, blockchain RPC/explorers (Blockstream, Etherscan, Alchemy, Polygon), and IPFS pinning (Pinata).
4. **Offline Evidence Transfer** -> Case ZIP bundles exchanged across air-gapped or multi-agency hosts (`POST /cases/import`, `eob bundle import`).

## Threat Analysis and Mitigations

### 1. Untrusted Case ZIP Bundle Import (Tampering, DoS, Elevation of Privilege)

- **Threats:**
  - Zip slip (`../` or absolute archive paths) overwriting host files.
  - Decompression bombs exhausting server memory via spoofed ZIP header `file_size`.
  - Tampered `manifest.json` or binary artifacts bypassing validation.
  - Imported archives pre-stamped with `status="ANCHORED"` or arbitrary `chain_anchor` tx hashes falsely appearing verified in the local ledger.
- **Mitigations (`shared/case_transfer.py`, `services/case-engine/main.py`, `eob/core/bundle.py`):**
  - Every entry path is validated against null bytes, backslashes, drive prefixes, leading slashes, and `.` / `..` segments before reading.
  - Entry count (`EOB_MAX_ZIP_ENTRIES=200`), compressed bytes (`64 MB`), and uncompressed bytes (`100 MB`) are bounded inside `_read_bounded()` during streaming decompression (not trusting ZIP header sizes).
  - `checksum.sha256` and per-artifact `.sha256` files are mandatory and compared with `hmac.compare_digest()`. `eob bundle verify` also recomputes `canonical_sha256()` for every evidence record inside `manifest.json`.
  - Imported cases are forced into draft state (`status="CREATED"`, `created_by=<importer>`, `anchor_tx_hashes=[]`, `chain_anchor=None`), requiring `SUPERVISOR`/`OWNER` role and explicit on-chain re-verification.

### 2. Webhook SSRF and Secret Leakage (Information Disclosure, Tampering)

- **Threats:**
  - Registering webhooks pointing to loopback (`127.0.0.1`), private RFC-1918 CIDRs, or cloud instance metadata endpoints (`169.254.169.254`, `metadata.google.internal`) to scan internal services.
  - Plaintext webhook signing secrets exposed through `GET /webhooks` or unencrypted storage.
  - Dropped alerts from transient downstream outages.
- **Mitigations (`shared/net_guard.py`, `shared/webhooks.py`, `services/case-engine/main.py`):**
  - `assert_public_http_url()` resolves hostnames and rejects loopback, private, link-local, multicast, reserved IPs, embedded credentials, `.local`/`.internal` hostnames, non-HTTPS URLs in production, and domains outside `ALLOWED_WEBHOOK_DOMAINS` both at registration and immediately prior to HTTP delivery.
  - Secrets are encrypted at rest with Fernet (`WEBHOOK_ENCRYPTION_KEY` / `JWT_SECRET`), returned once on creation, and redacted in `GET /webhooks` (`WebhookPublicView`, `secret_redacted=True`).
  - Deliveries are HMAC-SHA256 signed (`X-EOB-Signature`), retried with exponential backoff, and moved to a bounded Dead Letter Queue (`GET /webhooks/dlq`) if retries fail.

### 3. Provider Spoofing and Fabricated Forensics (Tampering, Repudiation)

- **Threats:**
  - Silently substituting mock transaction graphs, random neural-network logits, or fake `"0xmock..."`/`"QmStub..."` blockchain anchors when external APIs or checkpoints fail.
  - Confusing heuristic outputs with calibrated ML classifier probabilities.
  - Cross-process nondeterminism (`PYTHONHASHSEED`) altering text fingerprints.
- **Mitigations (`eob/core/canonical.py`, `shared/provenance.py`, `services/*/main.py`):**
  - All anchoring and explorer failures fail closed (`HTTP 503` / CLI exit `4`). Simulated data runs only when `allow_simulated=true` or `--simulate` is set, sets `provenance.mode="simulated"`, skips Neo4j writes and anchor fields, and stamps PDF/UI banners (`"SIMULATED DATA — NOT EVIDENCE"`).
  - Uncheckpointed models run in explicit `mode="heuristic"` with `confidence=null` and `confidence_tier="unknown"`.
  - Canonical evidence digests derive exclusively from one deterministic serializer (`evidence-v1`).

### 4. Authentication, Rate Limiting, and Resource Bounds (Spoofing, DoS, Elevation of Privilege)

- **Threats:**
  - Unauthenticated calls to VoiceGuard/ShadowTrace/ChainEye inference endpoints or WebSocket streams.
  - Refresh-token replay after theft or logout bypass during Redis outages.
  - Privilege escalation via reused invite tokens, `VIEWER` mutations, self-deactivation/demotion locking out all `OWNER` accounts, or forged `X-Forwarded-For` headers bypassing rate limits.
  - OOM crashes from chunked request bodies bypassing `Content-Length`, unbounded job dictionaries retaining raw audio buffers, or slow synchronous Web3 calls blocking the async event loop.
- **Mitigations (`shared/auth.py`, `shared/middleware.py`, `shared/bounded_store.py`, `services/case-engine/auth.py`):**
  - `require_role(INVESTIGATOR+)` protects all mutating analysis and case submission routes across all four services; WebSockets verify JWT before `accept()`.
  - Redis token revocation fails closed when Redis is unreachable; refresh tokens enforce per-family reuse detection (replaying an old `jti` revokes the entire token family).
  - `INVITE_TOKEN` uses constant-time comparison and single-use consumption; `PATCH/DELETE /users/{id}` forbids self-deactivation and removing the last active `OWNER`.
  - Pure ASGI `RequestBodyLimitMiddleware` inspects streamed chunks for `413`; `RateLimitMiddleware` keys on verified `user.sub` and trusts `X-Forwarded-For` only from `TRUSTED_PROXY_CIDRS`; `BoundedTTLStore` enforces TTL + max entry count + max byte budget; VoiceGuard streams uploads via `SpooledTemporaryFile`, enforces per-user concurrency quotas (`429`), bounds WebSocket bytes/duration, and discards raw audio on exit.

