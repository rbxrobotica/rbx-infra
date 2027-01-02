# Thalamus coordination API — Phase 1 (ADR-0506)

**Status:** Phase 1 implementation, local/simulated validation and a
staging-only overlay (`apps/staging/thalamus-coordination-api/`);
**not deployed to production**, no production data migrated and no gateway
cutover. Production Mint/Cauê remain on the hardened SQLite ledger until the
migration gates in `docs/runbooks/THALAMUS-POSTGRES-MIGRATION-PLAN.md` are
met and the operator/Infra-resiliência authorize the move.

## Components

| File | Purpose |
|---|---|
| `schema.sql` | PostgreSQL schema: request_ledger, request_attempts, exposure_caps, response_blobs, coordination_instances, coord_leases, circuits, fencing sequence and indexes |
| `service.py` | `CoordinationStore`: transactional idempotency, replay, exposure caps, delivery evidence, reconciliation, fencing tokens, request/instance leases, recovery, blob references |
| `blob_store.py` | Decoupled replay blob backend interface: `postgres` BYTEA fallback or `filesystem` content-addressed atomic files; metadata stays in `response_blobs` |
| `http_server.py` | Authenticated stdlib HTTP API (`THALAMUS_COORDINATION_API_TOKEN`) |
| `client.py` | Standard-library HTTP client for gates/tests/gateway adapter later |
| `migrate_sqlite.py` | Offline read-only SQLite→PostgreSQL backfill with count/state/exposure/response reconciliation; refuses active requests unless `--allow-active` |
| `test_coordination_api.py` | PostgreSQL integration + HTTP concurrency/recovery/isolation/reconcile/migration tests (16 tests) |
| `Dockerfile` / `deploy.example.yml` | example image/build and staging-only manifest (NOT in production kustomization/ArgoCD; full staging overlay is `apps/staging/thalamus-coordination-api/`) |
| `../../../scripts/thalamus-coordination-smoke.py` | synthetic staging gate smoke (no paid inference) for auth/readiness/metrics/replay/fencing/caps/recovery/reconcile |

## Security/fencing invariants

- `request_id = sha256(tenant \0 client \0 key)`; fingerprint mismatch is
  `409 idempotency_key_conflict`, never a new dispatch.
- Every claim/reclaim gets a new monotonic `fencing_token` from PostgreSQL
  sequence `thalamus_fencing_token_seq` plus a random `owner`; all mutations
  require `(request_id, owner, fencing_token)` inside `SELECT ... FOR UPDATE`.
- Dispatch (`attempts/dispatch`) requires an unexpired request lease; if a
  replica/instance disappears (`coordination_instances.lease_expires <= now`)
  or request lease expires, another replica can recover active work:
  - non-dispatched attempt → `not_dispatched`/`released`, request
    `not_executed` (safe retry with same logical key);
  - dispatched/ambiguous → `outcome_unknown`/`unknown`, never automatically
    redispatched;
  - old owner/fencing token is rejected after recovery.
- Idempotency/exposure limits are transactional in PostgreSQL; concurrent
  reserve attempts lock `exposure_caps` rows to prevent write skew.
- Replay ciphertext is stored opaque through `BlobStore` (gateway encryption
  remains opaque here in Phase 1; compression must happen before encryption).
- FinOps vocabulary follows ADR-0031: `reserved_micros`, `actual_micros`,
  `settlement_state`, `monitored_cost` in `cost_json`; reconciliation decisions
  (`not_executed`, `billed`, `unavailable`) follow ledger rules and never
  create duplicate provider dispatch.

## HTTP endpoints (Phase 1 contract)

- `GET /healthz`, `GET /readyz` (DB + schema version)
- `POST /v1/instances/heartbeat`
- `POST /v1/requests/begin` (`wait_seconds` bounded poll for in-flight replay)
- `POST /v1/requests/renew` (renew active owner/fencing lease; rejects fencing loss)
- `POST /v1/attempts/reserve`, `/dispatch`, `/settle`, `/release`
- `POST /v1/requests/finish`, `/finish_exception`, `/delivery`, `/reconcile`
- `GET /v1/requests/{id}`, `GET /v1/snapshot`, `GET /metrics` (Prometheus-format aggregate metrics)
- `POST /v1/maintenance/recover`, `/purge`, `/reconcile_blobs`
- `POST /v1/exposure_caps`
- `POST /v1/leases/acquire|release|owns` (conversation/shared resource leases
  with fencing)

## Local validation

Run a disposable PostgreSQL 16 container and the test suite:

```bash
podman run --rm -d --name thalamus-pg-test \
  -e POSTGRES_PASSWORD=test -e POSTGRES_USER=test -e POSTGRES_DB=test \
  -p 127.0.0.1:55432:5432 docker.io/library/postgres:16
python3 -m pip install --target /tmp/opencode/pydeps 'psycopg[binary]==3.3.6'
PYTHONPATH=/tmp/opencode/pydeps python3 -B -m unittest discover \
  -s infra/llm-gateway/coordination-api -p 'test_coordination_api.py' -v
podman rm -f thalamus-pg-test
```

Tests cover durable idempotency/replay/expiry/fencing, replay blob caching
(postgres + filesystem + store limit + purge), abrupt instance lease loss and
reclaim/`outcome_unknown` recovery, concurrent exposure cap and wait/replay,
financial exposure/delivery/reconciliation, HTTP auth/client roundtrip,
two-HTTP-server abrupt replica death/recovery + request lease renewal +
`/metrics`, blob failure between put and commit/orphan reconciliation,
deferred filesystem deletion, multi-tenant isolation/caps, delivery failure
after completion, atomic migration rollback, and SQLite backfill
reconciliation. They skip when PostgreSQL/psycopg is absent. `http_server.py`
runs a 15s maintenance loop (recover/purge/expire leases) and reconciles blobs
every `THALAMUS_COORDINATION_RECONCILE_INTERVAL_SECONDS` (default 300s); `GET
/metrics` exposes aggregate `thalamus_coordination_*` gauges plus normalized
HTTP request latency/status histograms; secrets/ciphertext/request ids are
never logged or used as metric labels. `lookup`/`snapshot` use repeatable-read
read-only transactions; blob objects are request-scoped content-addressed
objects and deletes are deferred until commit. Staging deployment/gates:
`apps/staging/thalamus-coordination-api/README.md` and
`docs/runbooks/THALAMUS-COORDINATION-STAGING-GATES.md`.

## Backfill

```bash
PYTHONPATH=/tmp/opencode/pydeps python3 -B \
  infra/llm-gateway/coordination-api/migrate_sqlite.py \
  --sqlite /path/to/frozen-routes.sqlite \
  --database-url postgresql://... \
  --blob-backend filesystem --blob-dir /var/lib/thalamus-blobs \
  --report /tmp/opencode/thalamus-backfill-report.json
```

The importer refuses active requests by default, refuses a non-empty target,
copies replay ciphertext to the configured blob backend and fails on any
count/state/attempt/exposure/response reconciliation mismatch. Rollback and
cutover gates remain in `THALAMUS-POSTGRES-MIGRATION-PLAN.md`.
