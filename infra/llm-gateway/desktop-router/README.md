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
