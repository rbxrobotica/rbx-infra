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
`x-codex-session-id`, `thread-id` and `x-codex-thread-id`; turn metadata may also
supply `thread_id`, `conversation_id` or `session_id`. Otherwise a conversation
ID or `previous_response_id` scopes the reservation. Parent and child/subagent
threads therefore proceed independently even when they share inherited history
or item IDs. Response/item identifiers remain ownership evidence for affinity:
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
`client_cancelled`. Provider 429 is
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
   serializes under the unified reservation/admission flow.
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
exposure reservation/reconciliation and crash recovery remain P1; cross-node
HA and coordinated storage remain P2. Local FIFO admission and file locks rely
on one bridge's shared process/PVC semantics and are not a cross-node queue;
conversation waiters are accounted in the local pending queue, while cross-node
file-lock contention is still resolved by the lock file after local reservation
waiting. In-flight disconnects after dispatch are still governed by provider
observation and are never automatically redispatched; budget/quota
classification depends on policy denial metadata containing stable budget/quota
markers. Queue metrics are currently audit log events, not Prometheus counters.

## P2 — graceful termination and durable idempotency proposal

The generated Mint and Cauê bridges handle SIGTERM/SIGINT by closing inference
admission and returning HTTP 503 from `/readyz`. A new authenticated inference
receives HTTP 503 before dispatch. In-flight requests retain their admission
slot through the response write, and the callback listener remains available
throughout the drain. After all admitted work completes, both listeners stop.
The drain has a maximum duration of 600 seconds, after which interruption is
possible. This deadline is an operational bound and does not authorize replay.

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

### Durable idempotency (proposed decision, pending implementation)

* Establish a stable identifier for each logical Responses request, preserved
  across client transport retries. A conversation or turn ID can span multiple
  inference calls and cannot serve as that identifier. A body hash alone can
  identify intentionally repeated requests as duplicates.
* Scope the identifier to an authenticated client/tenant and bind it to a
  canonical request fingerprint. Atomically reserve the key in a durable
  shared transactional store before authorization/dispatch. A reused key with
  a different fingerprint returns a conflict.
* Record dispatch and release evidence, route and attempt identifiers, and
  delivery state. After a crash, any reserved key for which dispatch cannot be
  excluded remains `outcome_unknown` until reconciled. Never start another
  paid attempt for that key based on a transport error alone.
* Only replay a completed response from an authorized durable response store
  with bounded retention, access isolation and encryption. Verify Codex's
  retry identifier semantics and approve response storage before enabling this
  behavior. A repeated request whose outcome is unknown must communicate that
  status without creating another dispatch.
* Preserve the distinction between budget (authorized spending possibility),
  monitored spend (proxy usage evidence), and billed spend (provider billing
  evidence). Deduplication limits repeated invocations; it cannot establish
  whether an ambiguous upstream invocation was billed.

The implementation gate is end-to-end validation of a stable per-request key,
shared transactional storage across failure domains, and response recovery
without a second provider invocation. Current circuit breaker, fallback and
no-automatic-replay rules continue to apply.
