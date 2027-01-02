# Desktop router pilot

Phase 1 keeps the existing Mint token and Cauê ZITADEL paths, with a single
advertised `thalamus-auto` Responses alias. The bridge accepts the existing
explicit `deepseek-flash` alias during migration, while Pro is rejected. The
policy callback authorizes and audits every actual model attempt, including a
fallback; opaque continuation context is never sent to a different provider. Completed text exchanges may migrate under the P1 rules below.

The two baseline files are the private desktop bridge sources installed on
29 December 2026 before this change. `render.py` produces the single-file
ConfigMap payload while preserving platform-specific authorization, listeners
and callback bindings. Run `python3 -B -m unittest -v test_router` and render
both profiles before deployment. Changes to a snapshot must be reviewed against
its live ConfigMap and deployment. Rollback is restoring the previous source
and policy ConfigMaps and restarting the respective deployments.

| Request | Initial candidate order |
|---|---|
| Engineering, economics, market research, logistics, general | DeepSeek, then Luna |
| Bounded task with correlation | Luna, then DeepSeek |
| Recognized continued conversation | Pinned actual provider |
| Unknown auto continuation | Typed refusal; start a new task |

`/run/mint/deepseek` and `/run/mint/openai` are the respective cluster-mounted
credentials. The latter is optional: its absence excludes Luna. Both actual
model IDs must appear in the dedicated desktop policy. Never put a provider
key in a desktop TOML/catalog. A quota or explicit upstream availability error
on a fresh request permits at most one alternate eligible provider attempt,
with distinct dispatch/release receipts linked by `route_id`. Denials,
validation errors, unknown continuations and nonportable pinned provider contexts cannot
be retried across providers. Late failures are returned without a new attempt.
The bridge bounds requested output to 32,768 tokens for auto requests.

Fresh auto requests run a semantic classifier, in order: Mistral 5 Nano
(`mistral-5-nano`), Luna (`gpt-6-luna`), then the deterministic rules.
Each available classifier receives only the most recent user text (up to 4,000
characters), a fixed classification instruction, and a 256-token output cap.
The classifier accepts only the six enumerated task classes. Provider errors,
missing credentials and invalid classifications advance the chain. A failed
policy/audit callback stops the request. Each classifier attempt is authorized
and released through the same governance callback as inference, with its own
receipt and the shared `route_id`; the release records the classification or
`failed`, and final inference records `classifier_source`. Mistral is accessible
only through the private classifier path. Actual inference is still DeepSeek or
Luna. Affinity avoids additional classification calls on continuations.

The deterministic fallback searches the user text for logistics, market research, economics and engineering keywords
first, then bounded-task keywords (summary, extraction, translation, etc.), and
otherwise selects general. The rules are provisional and classify only bounded user text. The default low effort is raised automatically for detected complex architecture, production, incident, security, permission, migration and related tasks. Explicit high effort remains supported. Codex app control receipts from thread creation or messaging, without a model-side call ID, are translated into ordinary user messages before routing and provider dispatch, preserving their delegated prompts. Other tool outputs still require established affinity. This is the
legacy bridge pilot, not the new governed `/rbx/v1` lifecycle or a trained
classifier. Set `THALAMUS_AFFINITY_DB=/var/lib/thalamus-affinity/routes.sqlite` on each
bridge and mount a separate persistent ReadWriteOnce volume at
`/var/lib/thalamus-affinity`. Using separate volumes preserves the identity
boundary between Mint and Cauê. Each successful response commits SHA-256
fingerprints of the thread, response and item identifiers with its actual
model before delivery. A restart opens the same SQLite database and uses
its saved affinity without reclassification. The database contains neither
conversation content nor credentials. The durable mode does not evict older
routes at the in-memory cache limit, and fails closed on storage errors or
conflicting affinity. Use the Recreate deployment strategy during migration from the legacy callback implementation. Sessions whose old affinity was already lost must be
recovered from independently verified provenance or started in a new thread.
The local-path storage available in this cluster survives pod restarts;
node/disk loss requires backup or replicated storage for recovery. It retains the
existing buffered Responses SSE delivery. The per-attempt cost receipt is an
estimate from provider-reported usage; DeepSeek peak pricing is used as a
conservative upper tariff. Durable cross-run dollar reservations, invoice
reconciliation and evaluation-driven adoption are subsequent Thalamus work.

The Mistral Nano and Luna routing evaluations are separate Verentir workflows.
For the classifier rollout, mount the Mistral key at `/run/mint/mistral` in both
bridges and authorize `mistral-5-nano` in the dedicated desktop policies along
with the existing two model IDs. The public bridge continues to reject explicit
Mistral requests. Mistral usage is recorded as tokens; its dollar estimate is
unknown pending a verified price book. Rollout requires operator approval for
secret staging, policy updates and bridge deployment changes.

Live compatibility test, 29 December: Codex CLI 0.177.1 used the virtual alias
and read a synthetic file via a local command tool, returning the expected
marker. The turn reported 372,918 input tokens, of which 196,864 were cached,
and 89 output tokens. A separate small direct Responses tool-call/replay test
also succeeded. DeepSeek's Responses API is stateless: the client must replay
full input and output history, including tool calls. A synthetic request using
only `previous_response_id` and a tool output returned HTTP 400 upstream,
as documented by the provider. The working Codex loop performs full replay.
See https://api-docs.deepseek.com/guides/responses_api/ .

## P1 — resilient transport and same-session fallback

For a continued session, the original provider is attempted first to preserve
its cache. If it has a retryable availability/quota failure or the credential
is unavailable, one alternate provider can be attempted when the request
contains complete, self-contained text exchanges. The dispatch and release
receipts share a route ID and record the original provider and failure status.
After a successful release, the new affinity is committed atomically. Old
provider reasoning is removed only when a visible completed assistant answer
exists, and only its hash is retained. Requests containing pending tools,
provider references, attachments, or compaction state remain pinned. The
alternate receives the full portable text history, so the first migration can
incur an uncached input charge. The next turn stays on the new provider.

SQLite now coordinates callback authorizations across bridge processes using
one-use metadata digests and expiring receipts. The initiating bridge holds
its inference payload locally. File locks serialize overlapping routes sharing
the same local volume. Use this design only with the existing local filesystem.

Rollout requires explicit production approval. Recommended order:

1. Verify the live selectors, ports, mounts, three authorized SSH node source addresses and policy
   bindings against the current cluster. Back up both affinity databases and
   the current ConfigMaps. Render both gateway scripts and run the tests.
2. Update each bridge in turn, using Recreate and one replica until the old
   callback implementation is completely replaced. Verify authentication,
   actual dispatch/release receipts, continued sessions and callback isolation.
3. Apply `p1-mint-ingress.yml`. Verify from each existing authorized SSH node
   that the private Service answers `/models` with HTTP 401 and that an
   authenticated synthetic turn succeeds. Validate the exact ingress policy
   with the active CNI before enabling the bootstrap transport supervisor.
4. On Mint, confirm the RWO claim supports concurrent pods on its bound node,
   add startup/readiness checks on the Responses and callback listeners, then
   switch to RollingUpdate (maxSurge 1, maxUnavailable 0) with two replicas.
   Apply `p1-mint-pdb.yml` only after both replicas are healthy. Exercise callback
   routing across instances and terminate one bridge pod during a synthetic
   series to verify recovery. All replicas still depend on the same disk/node.
5. Cauê's Tailscale identity must stay unique. Its gateway cannot be replicated
   with the current combined Tailscale/gateway pod. Separate private ingress
   from inference workers before scaling, and provision independent ingress
   identities if redundant ingress is required. Do not clone the existing
   Tailscale identity. Policy workers also require independent HA validation.

Full node-failure tolerance requires replicated affinity storage (including
transactional locking semantics) and validated redundant authenticated SSH/Tailscale
entry points. The cluster currently uses local-path RWO storage. A second pod
on that node protects against pod failure only. Do not scale either bridge
across nodes with separate affinity databases.

## P0 — bounded recovery and circuit breaker (ADR-0031)

Desktop Responses continue to be buffered with the existing 12 MiB limit and
terminal-event validation before the governed release receipt. A truncated,
malformed or otherwise unverifiable reply is recorded as `attempt_outcome:
unknown`. Its provider status, when a response header was received, is retained
separately. No automatic second inference is dispatched after an ambiguous
transport failure or HTTP 5xx. No same-model automatic retry is enabled. A
provider rejection (402/429), an unavailable credential, or a skipped open
circuit can select an otherwise eligible alternate under the P1 history rules.
Classifier rejection can try the second classifier; ambiguous classifier
outcomes use the existing programmatic rules. Each actual provider invocation
has a distinct attempt ID under the same route ID, with dispatch/release receipts.

The account-local circuit is persisted with the existing affinity database,
shared by processes mounting that volume. Two transient observations no more
than 120 seconds apart open the circuit for 60 seconds. HTTP 429 opens it for
at least 60 seconds, and 402 for at least one hour. Valid provider `Retry-After`
values extend the cooldown. After eligibility, one leased half-open attempt
can proceed; stale generations cannot close an open circuit. These are initial
pilot settings. Circuit skips are logged with route and attempt IDs and cause
no provider invocation. The probe is an otherwise authorized request, never an
extra background inference. Mint and Cauê have independent databases and hence
independent circuits until a shared transactional store is deployed.

The release adds `monitored_cost_micros`, `monitored_cost_currency` and the
versioned `monitored_cost_tariff` when known, while preserving legacy fields for
existing readers. Missing monetary evidence remains null; HTTP outcomes do not
establish a provider charge. Mistral usage has no verified tariff in this pilot.
Provider invoices, reconciliation, pending exposure reservations, atomic hard
monetary caps across callers, durable deduplication of desktop resubmissions,
and incremental streaming with an appropriate authorization/release protocol
remain implementation gates. Do not enable automatic replay of uncertain
requests or claim a financial hard cap based on the circuit breaker alone.

See [ADR-0031](https://github.com/rbxrobotica/rbx-governance/blob/main/docs/adr/ADR-0031-ai-finops-and-inference-resilience.md).

### Bounded admission, conversation isolation and auditable errors (P0.1–P0.5)

Ingress logs a credential-free correlation event before authentication or
admission. An incoming valid `X-Correlation-Id` or `X-Request-Id` is preserved;
otherwise the bridge generates an opaque 32-hex identifier. Every inference and
error response carries `X-Correlation-Id`, and structured errors include it in
the JSON body. Telemetry records correlation, tenant/user identifiers, path,
phase, reason, source, category, status, retry eligibility, `next_eligible_at`
when known, dispatch occurrence, queue depth and queue wait. Prompt content,
credentials and provider keys are never logged.

Conversation identity is the logical thread/conversation, never historical item
IDs. Supported thread headers are `session-id`, `session_id`, `x-session-id`,
`x-session-affinity`, `x-opencode-session-id`, `x-opencode-session`,
`x-codex-session-id`, `thread-id` and `x-codex-thread-id`; Codex turn metadata
(`x-codex-turn-metadata`, up to 8192 bytes) takes precedence and may supply
`thread_id`, `conversation_id` or `session_id`. Otherwise a conversation ID or
`previous_response_id` scopes the reservation. Parent and child/subagent
threads therefore proceed independently even when they share inherited history,
item IDs or the outer Codex session header. The gateway emits a content-free
`conversation_scope` audit event (`scope_kind`, tenant and scope hash) to
correlate waiters and holders without logging raw thread IDs or headers. Response/item identifiers remain ownership evidence for affinity:
they are checked against the authenticated tenant and cross-tenant reads are
rejected with `cross_tenant_access_denied`.

Same-conversation transitions use FIFO local waiters plus a tenant-scoped
SHA-256 lock filename under the affinity volume's `route-locks` directory; lock
files are not sharded, avoiding false collisions. In durable mode, legacy P1
unscoped affinity rows are lazily migrated on first authorized access, with
ownership recorded for response/item keys. The conversation lock is acquired
before an execution slot is requested, so waiting on a conversation never
consumes one of the three execution slots, and locks and slots are released on
every exit.

All pending work shares one bounded FIFO pending accounting in `GracefulDrain`:
requests waiting for a busy conversation reservation and requests waiting for
execution capacity are both counted against the global queue limit and against
tenant and per-tenant-user limits. Conversation waiters do not consume
execution slots; once a conversation reservation is granted they transition to
capacity waiters without losing their queue position or per-tenant/user count.
A new request uses an immediate reservation/admission fast path only when no
waiter ahead needs capacity; otherwise it is queued. This keeps independent
conversations concurrent while preventing same-conversation contention from
bypassing the global, tenant or user bounds.

One monotonic admission deadline starts at ingress of `mediate` and covers both
the conversation-reservation wait and the execution-capacity wait. The deadline
is checked before granting a conversation reservation, before admitting a slot,
and again immediately before any classifier or provider dispatch. `timeout=0`
or an explicitly expired deadline is rejected even when a slot is free; expired
or canceled requests return a structured local error with
`dispatch_occurred: false`, release pending leases, conversation locks and
execution slots, and never invoke policy dispatch/release, classifier or
provider. Provider connect/processing timeouts remain independent and begin only
after admission and dispatch. Per-tenant and per-tenant-user queue limits
prevent one caller from occupying the whole queue. Disconnect polling while
waiting for a conversation lock or capacity cancels the request before dispatch.
`/readyz` reports 503 while draining. Configuration is read by the rendered
bridge at startup:

| Environment variable | Default | Meaning |
|---|---|---|
| `THALAMUS_MAX_QUEUE` | `32` | Maximum pending requests, including conversation-reservation and capacity waiters (three active slots are additional) |
| `THALAMUS_ADMISSION_DEADLINE_SECONDS` | `30` | Monotonic end-to-end admission deadline covering conversation-reservation and capacity waits |
| `THALAMUS_MAX_QUEUED_PER_TENANT` | `8` | Maximum pending requests for one tenant |
| `THALAMUS_MAX_QUEUED_PER_USER` | `4` | Maximum pending requests for one tenant+user identity |
| `THALAMUS_IDEMPOTENCY_WAIT_SECONDS` | `30` | Bounded wait for an identical in-flight request before returning `idempotency_request_in_progress`; enables client retries to receive replay without a second dispatch |
| `THALAMUS_MAINTENANCE_INTERVAL_SECONDS` | `30` | Background ledger maintenance cycle (expired ciphertext purge, lease recovery, stale coordination cleanup, passive WAL checkpoint after purge) |
| `THALAMUS_MAINTENANCE_PURGE_LIMIT` | `16` | Maximum expired response rows purged per background maintenance cycle (each row its own small transaction; request paths no longer purge) |
| `THALAMUS_SQLITE_BUSY_TIMEOUT_MS` | `15000` | SQLite busy timeout for ledger/coordination/circuit/affinity writers; bounded wait for transient lock contention under CPU/disk pressure |
| `THALAMUS_STORAGE_PROBE_INTERVAL_SECONDS` | `10` | Background lightweight write-probe interval for storage degradation detection (separate daemon from maintenance) |
| `THALAMUS_STORAGE_PROBE_TIMEOUT_MS` | `250` | Short busy timeout for the lightweight storage write probe; two consecutive failures mark storage degraded and fail closed admission |
| `THALAMUS_RESPONSE_PREVIOUS_KEYS` | unset | Whitespace/comma-separated previous vault keys for rotation decryption; active `THALAMUS_RESPONSE_KEY` encrypts new responses |
| `THALAMUS_RESPONSE_COMPRESSION` | `none` | Replay response encoding: `none` (v2) or `gzip` (v3, only when compressed is smaller; gzip before AES-GCM; decrypts v2+v3; default off/staged pending rollout) |
| `THALAMUS_AFFINITY_DB` | unset | Durable affinity/callback/circuit/lock state path |

Actionable failures use `{"type":"error","error":{...}}` with `code`/`reason`,
human-readable `message`, `source` (`local`, `provider`, `policy`, `circuit`),
`phase`, `category`, `status`, `retryable`, `dispatch_occurred`,
`correlation_id`, and optional `provider_status`, `retry_after` and
`next_eligible_at`. Local admission/conflict rejections are HTTP 429 with
`source: local` and `dispatch_occurred: false`; distinct reasons include
`local_admission_queue_full`, `local_admission_tenant_limit`,
`local_admission_user_limit`, `local_admission_deadline_exceeded`,
`session_reservation_conflict` and `local_service_draining`. A request whose
unified admission deadline expires while blocked on a busy conversation
reservation reports HTTP 429 `session_reservation_conflict` with `phase:
reservation`; deadline expiry while waiting for capacity reports
`local_admission_deadline_exceeded` with `phase: admission`; an already expired
deadline rejected before reservation/dispatch reports
`local_admission_deadline_exceeded`. Cancellation reports HTTP 499
`client_cancelled`; disconnect detection is also rechecked after policy
authorization and immediately before provider dispatch, so a client leaving
during a policy callback does not incur provider spend. Provider 429 is
`provider_rate_limited` with `source: provider`, `dispatch_occurred: true`,
`provider_status: 429` and `Retry-After` only when the provider supplied one.
A skipped circuit is `circuit_open` with real eligibility time. Policy denials
are mapped to `budget_denied`, `institutional_quota_denied` or `policy_denied`
without echoing policy content. Invalid JSON/model requests return HTTP 400
`invalid_request`. No local rejection invents `Retry-After` or creates provider
spend.

P0.1–P0.5 acceptance criteria covered by regression tests:

1. Same-conversation saturation: with `THALAMUS_MAX_QUEUE=1`, one active
   conversation request, a same-conversation waiter consumes the single pending
   position, further same-conversation requests receive `local_admission_queue_full`
   with `dispatch_occurred: false`, and no execution slot is consumed while
   waiting for the conversation reservation.
2. Global, tenant and tenant-scoped per-user pending limits apply equally to
   conversation-reservation waiters and capacity waiters; releasing or
   cancelling a waiter clears all counters.
3. An expired monotonic deadline — including `acquire(timeout=0)` with a free
   slot and the exact monotonic boundary — rejects as
   `local_admission_deadline_exceeded`.
4. Deadline expiry while waiting for a conversation reservation returns a
   structured 429, releases the pending lease and leaves the lock available;
   provider/classifier dispatch count is unchanged.
5. Deadline expiry while waiting for execution capacity returns structured 429
   `local_admission_deadline_exceeded`, releases pending lease and conversation
   lock, and performs no dispatch (even for an `AUTO` request that would have
   invoked the classifier).
6. Cancellation during reservation wait and during capacity wait returns 499
   `client_cancelled` with `dispatch_occurred: false`, clears pending/active
   state, releases the conversation lock, and never dispatches the canceled
   request. A real HTTP socket disconnect while queued is detected by the
   cancellation polling and produces the same release/no-dispatch behavior.
7. Provider and classifier failure paths after admission release execution
   slots, pending state and conversation locks and allow a subsequent request
   on the same conversation to succeed.
8. Every rejected, expired or canceled request above has zero classifier or
   provider dispatch; rejected work creates no policy dispatch/release,
   monitored spend or billed spend.
9. Independent conversations and parent/child subagents with shared history
   proceed concurrently on both rendered profiles; same-conversation work
   serializes under the unified reservation/admission flow. Codex turn metadata
   takes precedence over generic session headers for thread identification,
   matching the idempotency ledger and isolating child agent reservations.
10. Integrated Mint and Cauê profiles rerun the multi-client load regression and
    the P0.5 deadline/reservation/concurrency diagnostics.

P0 evidence (run without paid inference):

- `python3 -B -m unittest -v` — 38 tests pass (31 existing tests plus 7 new
  P0.5 regression tests; all 31 earlier tests still pass). The earlier suite
  covers each local 429 path, provider 429 vs circuit-open metadata, policy
  budget/quota vs invalid request, tenant isolation and legacy migration,
  shared-history subagents, same-thread serialization, cancellation before
  dispatch, and no execution slot held while waiting a conversation lock.
- Deterministic P0.5 diagnostics emitted by the suite on both Mint and Cauê:
  - `p0_5_reservation_queue`: `max_queue=1 pending_reservation=1 rejected=1
    dispatch=2 max_active=1` per profile.
  - `p0_5_deadline_regression`: `reservation_expired=1 capacity_expired=1
    rejected_dispatch=0` per profile.
  - `p0_5_concurrency_regression`: `parent_child=2 independent=2 max_active=2`
    per profile.
- Simulated-provider load regression (`test_p0_4_...`) on both Mint and Cauê
  profiles: Codex parent continuation, child/subagent with shared history,
  five independent sessions and two Responses-compatible OpenCode fixture
  sessions (nine accepted requests, simulated 200 ms provider delay). Observed
  9 accepted / 9 provider dispatches / 9 releases, `max_active=3`, no duplicate
  dispatch, no unexplained 429, and approximately 0.4 s maximum queue wait with
  all responses HTTP 200. Queue depth/wait/outcome metrics are emitted in
  `audit_event` JSON lines (`desktop_ingress`, `admission_queued`,
  `admission_admitted`, `admission_rejected`, `inference_response`,
  `provider_skipped`, `delivery_interrupted`).
- Both rendered scripts compile after every change:
  `python3 -B render.py mint /tmp/mint-gateway.py` and
  `python3 -B render.py caue /tmp/caue-gateway.py`.

Rollout and rollback for P0 require explicit operator approval and are separate
from implementation approval:

1. Back up the existing affinity SQLite database and both bridge ConfigMaps.
   Render both profiles and run the full test suite; review the generated
   single-file bridges against the live ConfigMap and deployment.
2. Roll out during low load, one bridge at a time, using the existing replica
   and strategy constraints. Verify `/readyz`, one known continued thread (legacy
   affinity migration), a new classifier-routed turn, authenticated errors with
   correlation IDs, a same-conversation saturation/deadline check showing
   reservation waiters in `admission_queued` / `admission_rejected` with
   `dispatch_occurred: false`, and that provider dispatch/release receipts match
   accepted requests.
3. Roll back by restoring the previous source and policy ConfigMaps and
   restarting the respective deployment. Because the older bridge cannot read
   tenant-scoped affinity rows, restore the pre-rollout affinity backup if
   rollback must preserve affinity for sessions established before rollout;
   otherwise expect pinned continuation sessions to require recovery/new threads.

### Read-only rollout validation helper

`rollout_check.py` uses only `kubectl get` (or local input) and never mutates
the cluster; its backup commands are printed for an explicitly authorized
operator to run separately.

- `python3 -B rollout_check.py preflight mint` and `... preflight caue` compare
  the live Deployment, code ConfigMap, PVC/PV and desktop policy against the
  current rendered bridge. The report checks the affinity mount/env,
  read-only code binding, rollout strategy, readiness/termination grace,
  required policy models and single-node `local-path` storage warnings, and
  prints backup identifiers/commands. Add `--expect-rendered` for post-rollout
  verification; it fails unless the live ConfigMap matches the render.
- `python3 -B rollout_check.py audit mint` (or `caue`) reads bridge logs from a
  file or stdin. It parses `audit_event` JSON lines and receipt lines, verifying
  that local `admission_rejected` events carry a correlation ID and
  `dispatch_occurred: false`, that no rejected correlation also dispatched, and
  that dispatch/release receipt IDs are unique. It exits non-zero on violation
  and reports ingress, admission reasons, queue wait, response statuses and
  provider attempts/models/statuses.

Read-only preflight on 30 December 2026, before any rollout, reported
`pending-rollout` with zero blocking errors on both profiles. Mint
`mint-deepseek-code-p2-529cf0d` has graceful drain and durable callback
coordination but lacks the PR #500 admission-deadline/session-reservation code
(`admission_deadline=false`, `legacy=false`, `local_admission_queue_full=false`);
Cauê `thalamus-caue-code` lacks even the drain patch. Both affinity PVCs are
Bound 1 GiB ReadWriteOnce `local-path` volumes pinned to node `tiger`; both
desktop policies authorize `deepseek-flash`, `gpt-6-luna` and
`mistral-5-nano`. Mint runs two replicas (RollingUpdate, `maxUnavailable: 0`)
with a readiness probe and 630-second termination grace; Cauê runs one replica
(Recreate) in the combined Tailscale pod with no readiness probe and default
termination grace. Neither desktop bridge Deployment is managed by the ArgoCD
`llm-gateway` application, and ConfigMap updates do not restart pods, so an
authorized rollout must apply the ConfigMap and restart the Deployment; the old
pod template must be backed up before restart for rollback.

Unresolved risks / next gates: the OpenCode P0.4 case uses a simulated
Responses-compatible client fixture; live OpenCode protocol conformance and
client error rendering remain P3. Durable request identity/idempotency,
exposure reservation/reconciliation and crash recovery are implemented in the
generated bridges (P1 below) but are not deployed until an authorized rollout;
cross-node HA and coordinated storage remain P2. Local FIFO admission and file
locks rely on one bridge's shared process/PVC semantics and are not a
cross-node queue; conversation waiters are accounted in the local pending
queue, while cross-node file-lock contention is still resolved by the lock file
after local reservation waiting. In-flight disconnects after dispatch are still
governed by provider observation and are never automatically redispatched;
budget/quota classification depends on policy denial metadata containing stable
budget/quota markers. Queue metrics are currently audit log events, not
Prometheus counters.

## P1 — durable request identity, exposure ledger and response replay

`request_ledger.py` is inlined into both generated bridges and uses the
existing affinity volume for its SQLite tables (`request_ledger`,
`request_attempts`, `exposure_limits`). The ledger is scoped by authenticated
`tenant` and bridge `client` (`mint` or `caue`), so identical keys from
different tenants or profiles never collide. Non-sensitive attribution is
stored explicitly: `user_label`, `session_hash` (SHA-256 of tenant + logical
conversation scope, never raw headers), and per-attempt `route_class`,
`classifier_source` and `attempt_index`; `scripts/export-thalamus-operational-cost.py`
(read-only, ADR-0031 vocabulary) exposes redacted per-user/session/task/model
cost and delivery/audit anomalies without prompts or credentials
(`docs/runbooks/THALAMUS-FINOPS-OBSERVABILITY.md`).

* **Stable identity.** An explicit `Idempotency-Key` (or
  `X-Idempotency-Key`) of 8–200 safe characters is authoritative and is bound
  to the canonical SHA-256 fingerprint of path plus JSON request body. Codex
  calls without an explicit key derive `codex-<sha256>` from the
  `x-codex-turn-metadata` installation/thread/turn/request_kind fields, path
  and payload fingerprint. Codex 0.177.1 reuses `thread_id` and `turn_id`
  across tool-loop calls, so the payload fingerprint distinguishes those calls
  while identical transport retries collapse to the same key. OpenCode 2.6.7
  derives `opencode-<sha256>` from its session aliases
  (`x-opencode-session-id`, `x-opencode-session`, `x-session-id`,
  `x-session-affinity`); when OpenCode headers are present the aliases must
  agree, while rotating `traceparent`/`b3` headers are excluded. A compaction
  or new tool-loop payload under the same thread/session headers is a distinct
  logical request, whereas a byte-identical retry of that payload reuses its
  key. Requests with neither an explicit key nor valid Codex/OpenCode metadata
  remain ephemeral and do not create ledger rows.
* **Exactly-once admission.** Before admission waiting or provider dispatch,
  `begin` atomically inserts the key as `active` or returns `in_progress`,
  `replay`, or a terminal outcome. A reused key with a different payload
  returns HTTP 409 `idempotency_key_conflict`. Every provider/classifier
  attempt is reserved as an `attempt_id`; `mark_dispatch_started` is persisted
  only after the dispatch policy callback is authorized and immediately before
  the provider HTTP call. A dispatch marker without a matching attempt is
  treated as ambiguous. If a lease expires or a process crashes before
  dispatch, the attempt is recorded as `not_dispatched`/`not_executed` and the
  key is safely reusable. If dispatch cannot be excluded, the request becomes
  `outcome_unknown` and later calls return HTTP 502
  `idempotency_outcome_unknown` with `dispatch_occurred: false`; no automatic
  provider retry is dispatched. A known provider rejection becomes `rejected`
  and returns 409 `idempotency_request_rejected` on reuse. Local
  policy/admission/budget failures before dispatch remain `not_executed` and may
  be retried with the same key. A retry that arrives while the identical
  request is still executing waits up to `THALAMUS_IDEMPOTENCY_WAIT_SECONDS`
  (default 30 s) before returning 409 `idempotency_request_in_progress`; if the
  original completes it receives the stored encrypted replay, and if the
  original was canceled/not_executed before dispatch the retry claims the same
  logical request and executes once.
* **Bounded response replay (off by default).** Completed HTTP 200 responses
  are stored only when `THALAMUS_RESPONSE_REPLAY=1` and
  `THALAMUS_RESPONSE_KEY` is set (at least 16 bytes; 64 hex characters or
  base64 accepted). The response is encrypted and authenticated with
  standardized AES-256-GCM via OpenSSL EVP (`ResponseVault` v2, 96-bit random
  nonce, 128-bit tag, associated data bound to the ledger request ID; the
  OpenSSL `libcrypto` already shipped with Python's ssl runtime is required,
  and replay fails closed if unavailable — no bespoke cipher fallback) and
  retained for `THALAMUS_RESPONSE_RETENTION_SECONDS` (default 900; values above
  the approved 900-second initial ceiling are rejected at startup). Total
  stored ciphertext is bounded by `THALAMUS_RESPONSE_STORE_LIMIT_BYTES`
  (default 134217728 / 128 MiB), and a single response by 12 MiB; a response
  that does not fit becomes `completed_no_replay` with a
  `response_replay_skipped` audit event instead of evicting another or
  filling the PVC. Expired ciphertext is purged **only by the background
  maintenance cycle** in bounded, isolated transactions (16 rows per cycle by
  default; request paths do not rewrite large expired BLOBs); a purge error
  logs `response_purge_failed` with error detail and never blocks new
  inference or makes an expired row replayable. Response encryption happens
  before the `BEGIN IMMEDIATE` write transaction; replay/expiry checks,
  `/metrics` snapshots, lookup, coordination/circuit reads use deferred WAL
  read transactions so they do not need the writer lock; a bounded
  `finish_exception` failure is queued and retried by maintenance instead of
  waiting for the 600 s lease. The daemon maintenance thread runs even with no
  traffic (startup + every 30s), drains deferred finalizations, purges expired
  rows, recovers expired request leases, cleans stale coordination rows and
  performs a non-blocking passive WAL checkpoint after purges. `/readyz`
  reports `expired_responses` count/ciphertext bytes and `storage_health`
  for monitoring. A separate lightweight probe thread (every 10s, 250 ms
  timeout) writes only `ledger_probe`; two consecutive failures mark
  `thalamus_storage_degraded=1` and admission returns 503
  `local_storage_unavailable` (`dispatch_occurred=false`, retryable) without
  waiting on the writer lock; a later successful probe clears degradation.
  Key
  rotation is supported by setting the new active `THALAMUS_RESPONSE_KEY`
  while listing previous keys in `THALAMUS_RESPONSE_PREVIOUS_KEYS`: old
  ciphertext decrypts during the retention window and new responses encrypt
  with the active key (see `docs/runbooks/THALAMUS-LEDGER-STORAGE.md`).

`/metrics` exposes aggregate Prometheus gauges for the ledger (request,
attempt and delivery states, expired ciphertext, exposure, monitored cost by
model, classifier attempts/cost/sources, fallback count, exposure-cap
utilization, replay configuration, SQLite page/freelist/WAL sizes), shared
coordination (active/expired slots and conversations), circuit-breaker state,
admission queues/rejections/wait and process-local request latency, outcome,
delivery and replay counters (see `docs/runbooks/THALAMUS-FINOPS-OBSERVABILITY.md`). It contains no prompts, response
bodies, keys or identifiers. Mint serves it on the desktop listener (`18192`);
Cauê serves it on the callback listener (`4000`) because its front listener is
loopback-only behind Tailscale. Both deployments carry `prometheus.io/scrape`
annotations and `apps/prod/llm-gateway/desktop-router/thalamus-desktop-metrics-prometheusrule.yml`
defines the alerts; see `docs/runbooks/THALAMUS-FINOPS-OBSERVABILITY.md`. Expired or corrupted ciphertext is purged, never delivered,
  and the request becomes `completed_no_replay`; reuse returns 409
  `idempotency_response_unavailable` rather than dispatching again. Replayed
  responses avoid admission and provider dispatch and include
  `X-Idempotency-Request-Id` and `X-Idempotency-Replayed: true`; fresh ledgers
  include the request ID with `X-Idempotency-Replayed: false`.
* **Delivery evidence separate from completion.** `finish_result` records
  `delivery_state=not_delivered` for a completed 200 response (or
  `not_applicable` for non-completed outcomes). Only after the HTTP response
  write succeeds does the ingress call `record_delivery`, setting
  `delivered_at`, `delivery_state=delivered` and incrementing
  `delivery_attempts`; a broken client connection records `interrupted`
  without erasing an earlier successful delivery. This distinguishes provider
  completion from client delivery in the ledger, `/readyz` (`delivery_states`)
  and the `response_delivery` audit event; an interrupted request remains
  recoverable with zero new dispatch while its encrypted response is within
  retention. `/readyz` also reports non-secret `response_replay` diagnostics
  (`enabled`, `key_present`, `retention_seconds`, `store_limit_bytes`).
* **Exposure caps distinct from budgets.** Optional
  `THALAMUS_EXPOSURE_CAP_MICROS` with `THALAMUS_EXPOSURE_CAP_PERIOD`
  (`day`, `month` default, or `total`) is enforced atomically inside the
  ledger transaction at attempt reservation. Reservations use a conservative
  ceiling from request byte length plus `max_output_tokens`/`max_tokens`
  (capped at 32768), ignoring cache discounts. `deepseek-flash` and
  `gpt-6-luna` have explicit ceiling tariffs; unpriced models such as
  `mistral-5-nano` are denied only when a cap is configured and are recorded
  as `unpriced`. Settled attempts use monitored cost when usage is available;
  missing usage, ambiguous transport outcomes and unsettled reservations keep
  the reserved ceiling counted, including across period boundaries. This
  exposure ledger is not a budget authorization, monitored-spend invoice, or
  provider billing reconciliation.
* **Reconciliation.** `RequestLedger.reconcile(request_id, decision)` accepts
  `not_executed` (releases dispatch exposure and marks the key
  `reconciled_not_executed`), `billed` with non-negative `billed_micros`
  (records provider billing evidence) or `unavailable` (keeps the conservative
  ceiling counted and blocks reuse). Only `outcome_unknown`/`not_executed`/
  `rejected` requests can be reconciled; conflicts and active leases are
  rejected, and `not_executed` is refused when any attempt already settled with
  a billable completion (operator must reconcile as billed/unavailable so paid
  attempts are never erased). `lookup` and `snapshot` expose redacted states, attempt accounting
  and total unsettled/settled exposure for auditing without request content.

The rendered gateway files are >256KiB; the generated ConfigMaps carry
`argocd.argoproj.io/sync-options: Replace=true` because kubectl client-side
apply's last-applied-configuration annotation is limited to 262144 bytes (see
`docs/ARGOCD-BEST-PRACTICES.md` and incident evidence 2027-01-02).

Operational notes: replay is enabled in production with per-profile mounted
Secrets (`mint-response-vault`/`caue-response-vault`, values never committed),
900 s retention and 128 MiB store limit; activation, rotation and
reconciliation procedures are in `docs/runbooks/THALAMUS-RESPONSE-RECOVERY.md`.
Storage/runtime limits, WAL/checkpoint, backup/restore and the SQLite vs
PostgreSQL architecture decision are in `docs/runbooks/THALAMUS-LEDGER-STORAGE.md`
and rbx-governance ADR-0506. The ledger key is never logged and responses
never appear in audit events. Lease duration is `THALAMUS_REQUEST_LEASE_SECONDS`
(default 600).
Back up the affinity SQLite database before rollout/rollback. The ledger shares
the existing single-node `local-path` RWO PVC, so cross-replica coordination is
limited to processes on the same node until the P2 storage/HA work. Tests:
`test_request_ledger.py` covers explicit, Codex and OpenCode identity, payload
conflict, encrypted replay/expiry/corruption, replay across process restart,
crash before/after dispatch, lease loss, transport ambiguity, reconciliation,
concurrent cap atomicity, stale-owner fencing on settle/release/finish,
cancellation after policy authorization before provider dispatch, and rendered
Mint/Cauê gateways with a simulated provider; the P0/P1 subset is 78 tests
(92 with `test_p2_failover.py`, 109 including rollout/GitOps suites). Client
continuity validation with real Codex CLI 0.177.1 and OpenCode CLI 2.6.7 is
recorded in `docs/runbooks/THALAMUS-RESPONSE-RECOVERY.md`.

## P2 — graceful termination and rollout patch

The generated Mint and Cauê bridges handle SIGTERM/SIGINT by closing inference
admission and returning HTTP 503 from `/readyz`. A new authenticated inference
receives HTTP 503 before dispatch. In-flight requests retain their admission
slot through the response write, and the callback listener remains available
throughout the drain. After all admitted work completes, both listeners stop.
The drain has a maximum duration of `THALAMUS_DRAIN_SECONDS` (default 600),
after which interruption is possible. This deadline is an operational bound
and does not authorize replay.

### Shared coordination, readiness and recovery reporting (implemented offline)

Replicas that mount the same SQLite volume now coordinate through
`coordination.py` (tables `shared_slots` and `shared_conversations` in the
affinity database). Every admission reserves an expiring shared execution slot
scoped by `THALAMUS_MAX_ACTIVE` (default 3), and every conversation reservation
acquires an expiring shared lease in addition to the local file lock. Leases
carry an owner token scoped by a per-process nonce (with `THALAMUS_INSTANCE_ID`
as label, generated when unset) so even duplicate instance labels never share
renewal/release ownership, and are renewed by a heartbeat while the process is
alive. The heartbeat renews only tokens still tracked as live by that process,
so a leaked row is allowed to expire instead of becoming a permanently renewed
orphan lock. A
crashed replica's slots and conversation leases therefore become available
after at most `THALAMUS_LEASE_TTL_SECONDS` (default 30) without any replica
releasing another replica's token. `reserve_scope` releases local ownership
and closes the lock descriptor before returning a failed acquisition; holding
it until caller context teardown previously caused a 30-second self-deadlock
on cross-replica contention (2027-01-01 incident `2353e6cb...`). Shared storage errors reject admission with
HTTP 503 `local_storage_unavailable` before dispatch and release any local
capacity. SQLite transaction contention keeps the existing bounded polling
loop, so a full shared capacity waits until the request deadline or until a
slot is released.

`/readyz` stays available to loopback probes without authentication (so the
existing Mint exec probe and kubelet-local checks keep working). External
callers must authenticate with the profile's normal client credential (Mint
bearer; Cauê bearer JWT verification); denied readiness requests return the
usual structured 401/403 error. A ready response reports `instance_id`,
`storage` (`ok`/`ephemeral`/`unavailable`), `coordination` counters,
`requests` states, `exposure_micros`, `unresolved_requests` and
`recovered_requests`. The probe verifies durable write access to the ledger
(`ledger_probe`) and coordination stats each time; it returns HTTP 503 while
draining, after storage failure, or if coordination is unreadable. Startup
recovery (`recover_expired`) runs before serving and is logged and reflected
in `recovered_requests`; unresolved `outcome_unknown` requests remain counted
and keep exposure reserved. A drain shutdown logs a summary with remaining
active requests, unresolved requests and reserved exposure.

The ledger now records a 5xx only as `outcome_unknown` when a provider dispatch
was actually recorded; pre-dispatch local rejections (storage failure, drain,
queue limits) are `not_executed` so the idempotency key can be retried after
recovery. Fencing is enforced before dispatch and on persistent transitions:
the generated bridge verifies the shared conversation lease is still owned
(`LockResult.still_owned`) before attempt reservation and again immediately
before `mark_dispatch_started`; the request ledger verifies owner and
unexpired lease on reserve, dispatch, settle, release, finish and reconcile.
An expired lease is never resurrected by heartbeat renewal, and a stale
instance that pauses or loses storage/partition after dispatch cannot settle
or finish as completed — recovery preserves `outcome_unknown` and the
reserved exposure. Requests rejected pre-dispatch due to a lost lease become
`not_executed` and are safely retryable with the same key once ownership is
valid again. Tests in `test_p2_failover.py` cover expiring slot and
conversation leases across instances, non-resurrection of expired leases,
ownership fencing checks (including storage failure), takeover after a crash,
authenticated readiness and storage failure for both profiles, drain
shutdown, startup recovery reporting, coordination-lease loss before dispatch,
request-lease loss during a provider call without redispatch, and a simulated
crash failover scenario that asserts no duplicate dispatch and reports
unresolved requests and reserved exposure.
Run `python3 -B -m unittest test_router test_request_ledger test_p2_failover`
(72 tests).

Residual fencing boundary: the provider HTTP call itself has no fencing token
(the provider API does not accept one). A healthy process renews its
conversation lease via heartbeat; if a process is paused/partitioned for
longer than `THALAMUS_LEASE_TTL_SECONDS` (default 30s) while a provider call
is still in flight, a retry of that same logical request waits the bounded
idempotency window then reports `in_progress`/`outcome_unknown` (no duplicate
dispatch), but a different next
turn on the same conversation could be admitted by another replica after
takeover. For strict conversation ordering under long pauses, configure the
lease TTL above the provider timeout or keep replicas on the shared-volume
scope until cross-node transactional coordination is available.

Cross-node guarantees remain gated on shared/replicated storage: the cluster
currently has only `local-path` RWO volumes, so this coordination is limited to
replicas that can access the same SQLite file (same node/volume). Before
scaling replicas across nodes, move the coordination and ledger tables to a
shared transactional database or replicating volume with an equivalent
transaction/lease contract; the small `SharedCoordination` API is intended to
allow that replacement without changing admission or reservation logic. No
manifest is applied to the cluster by this change.

For Mint, install the generated script and apply `p2-mint-drain-patch.yml` as a
strategic merge patch to `deployment/mint-deepseek` in `llm-gateway`, keeping
its existing RollingUpdate and PDB. The patch gives Kubernetes 630 seconds
for termination and checks readiness on the frontend plus callback listener.
The readiness exec probe uses a 15-second timeout and a 10-second period
after the initial 4-second probe timed out under Tiger node load.
The first replacement of an old bridge still uses its original shutdown
behavior. Schedule that rollout without active desktop inference. Confirm the
new pod probes and then exercise a controlled termination during an authorized
synthetic request, checking that only one dispatch and release are recorded.

Cauê's generated process implements the same drain. Its ordinary Tailscale
sidecar may receive termination independently and close the client connection
before inference finishes. End-to-end graceful termination on that profile
requires coordinated ingress termination or ingress separation, and its own
integration test. The Mint patch is specific to Mint.

### Durable idempotency and replay (implemented, disabled-by-default replay)

The P1 implementation above establishes a stable per-request key scoped to the
authenticated tenant/client and bound to the canonical payload fingerprint. It
atomically reserves keys and exposure on the affinity SQLite volume, records
dispatch/attempt/release evidence, turns crash-after-dispatch into
`outcome_unknown` without redispatch, and stores encrypted bounded responses
only when replay is explicitly enabled with a vault key. Reconciliation is
explicit and never inferred from absence of a response.

Remaining gates: production rollout and enabling replay require explicit
operator authorization and a mounted `THALAMUS_RESPONSE_KEY` secret; shared
cross-node transaction/lease guarantees and multi-replica storage failover
remain P2; provider billing reconciliation still requires external billing
evidence and must not be inferred from proxy usage. Current circuit breaker,
fallback and no-automatic-replay rules continue to apply.
