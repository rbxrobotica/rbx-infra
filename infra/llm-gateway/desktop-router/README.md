# Desktop router pilot

Phase 1 keeps the existing Mint token and Cauê ZITADEL paths, with a single
advertised `thalamus-auto` Responses alias. The bridge accepts the existing
explicit `deepseek-flash` alias during migration, while Pro is rejected. The
policy callback authorizes and audits every actual model attempt, including a
fallback; opaque continuation context is never sent to a different provider.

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
validation errors, unknown continuations and pinned provider contexts cannot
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
conflicting affinity. The Recreate deployment strategy avoids overlapping
bridge instances. Sessions whose old affinity was already lost must be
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
