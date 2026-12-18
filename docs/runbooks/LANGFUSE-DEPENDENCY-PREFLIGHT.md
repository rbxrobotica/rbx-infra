# Langfuse dependency preflight and jaguar baseline

Status: **the two corrected client-only profiles passed on jaguar**. The
restricted PostgreSQL HBA rule was reloaded and the temporary diagnostic
resources were removed. The Langfuse rollout remains blocked by separate
application capacity and control-plane stability checks.

## HBA operation and dependency verification on 30 November

At 00:09:58 BRT the reviewed HBA rule was added and reloaded on jaguar.
The before/candidate hashes matched, the existing 92 rules retained their
order, and the new TLS/SCRAM rule parsed as the 93rd. The PostgreSQL postmaster
start time remained unchanged. The original bytes are in a protected rollback
copy on jaguar.

Both first-round profiles authenticated to PostgreSQL over TLS, confirmed a
read-only transaction and rolled back. The clients then stopped on ClickHouse
HTTP 500. Two matching server log entries reported code 164 when the client
tried to set `readonly` on an HTTP GET. The corrected client uses an
authenticated GET with a fixed constant query that verifies the effective
read-only mode, without changing URL settings or reading tables.

The two corrected profiles, web and worker, subsequently passed PostgreSQL,
ClickHouse, Redis AUTH/PING and the signed empty-fixture S3 HEAD from jaguar.
Each Job finished and was removed before its successor. Final inspection found
zero diagnostic Jobs, Pods or ConfigMaps and the same existing Deployment
configuration and NetworkPolicies. No application was started.

The two runs and the separate 15-minute API observation are recorded in
[the execution receipts](../infra/evidence/langfuse-hba-window-20261130.json).

## Renewed observation and current diagnostic window

The operator subsequently authorized the two sequential client-only Pod
diagnostics, with no Langfuse startup or merge/sync. The
[renewed-window evidence](../infra/evidence/langfuse-live-20261129.json) records
the actual operations and remaining gates separately from the earlier proposal.

At 19:04:52 BRT the fixed signed S3 HEAD returned HTTP 404. No fixture was
created, changed or downloaded. The fixture remains unverified and complete
dependency qualification is blocked. An authorized partial client diagnostic
can still report earlier dependencies; if it reaches the same S3 404, the
unchanged client fails and the Job must not be presented as successful.

A new 31-sample read-only baseline ran from 19:05:14 to 19:10:14 BRT: minimum
available memory 21.429 GiB, local SELECT 1 p95 6.927 ms, socket connection p95
35.058 ms, 78–82 other clients and no lock waiters. The previously reviewed
guard limits are preserved; a new distribution does not silently relax them.
These observations still expire for admission after fifteen minutes.

All three API peers returned ready in the bounded preflight, and the three
diagnostic artifacts passed server-side dry-run. These are snapshots, not proof
that the etcd/API incident is resolved. Robson acknowledged a no-conflict window
until 19:25 BRT. Iteruno then acknowledged its own no-conflict window until
19:31 BRT. Both actual diagnostics ran within the common window; never reuse
these expired receipts as later admission. The operator did not authorize
fixture creation or application merge/sync through this diagnostic window.

### Actual sequential results and cleanup

The web Job was created at 19:14:14 BRT. It failed the first PostgreSQL step
in about 1.2 seconds. Its Job and Pod were confirmed absent at 19:15:27 before
the worker Job was created at 19:16:07. The worker failed the same step in about
1.2 seconds. Both clients were the unchanged pinned client-only package, with
live admission checks and no application/queue/backup entrypoint.

PostgreSQL's existing logs confirmed **no matching HBA entry**, with SSL
encryption, for the two Langfuse connections from `10.42.1.72` and
`10.42.1.73`. Jaguar's observed PodCIDR is `10.42.1.0/24`. TLS was enabled
(minimum TLSv1.2); the Langfuse role could log in, was not expired and had
CONNECT privilege. Those settings do not establish password correctness, but
the recorded rejection identifies a missing applicable HBA rule before the
client could complete its check. ClickHouse and Redis were not reached by
either fail-fast client; S3 was not reached inside a Pod. They remain unqualified.

The worker Job/Pod and temporary ConfigMap were removed with UID-precondition
foreground deletion, with cleanup complete by 19:16:54. A final API check found
no diagnostic resources and a source-hash process check found no owned observer.
The namespace, Deployment identity/configuration and NetworkPolicies remained
unchanged. No credentials, HBA rules, firewall settings or running applications
were modified. Sanitized results and deletion receipts are bound in the evidence.

### Guard failure after cleanup

The runtime guard exited 78 and retained its stop latch at 19:17:13, **after
all owned diagnostic resources were absent**. A delayed observation at
19:17:09 followed by one at 19:17:13 produced intervals of 16.18 seconds and
4.05 seconds; the latter violates the five-second minimum. The next collector
write encountered the closed reader and the owned collector exited. This is
not a successful complete watch, even though the local database reads in the
received samples succeeded. Do not clear the latch or expand the limits to
make this run green. The revised observer targets a ten-second schedule and
waits at least six seconds after emitting a sample before starting the next
read. This prevents a delayed sample from causing a catch-up burst. The guard's
five- to twenty-second cadence and silence limits are unchanged.

The regression reproduces the 16.18-second delay and measures 6.08 seconds
to the next observation. A new read-only baseline on jaguar completed all 31
samples, followed by a seven-sample live guard run from 19:41:20 to 19:42:20
BRT. The guard reached `complete` with 9.781–10.222 seconds between observations
and no new stop latch. The original latch remains preserved, and no diagnostic
Pod was created in the follow-up. See the
[remediation receipts](../infra/evidence/langfuse-remediation-20261129.json).

### Restricted correction prepared after the first window

The existing Langfuse Ansible role adds public node `/32` entries. The repository
already documents same-host, unsnat'd Pod traffic in
[the application checklist](ADD-NEW-APPLICATION.md) and
[the Plausible runbook](PLAUSIBLE-BRINGUP.md). The observed source addresses and
server rejection are consistent with that documented topology.

The [reviewed line](../../bootstrap/ansible/roles/langfuse-database/files/jaguar-pod-hba.conf)
is scoped to the observed jaguar PodCIDR:

```text
hostssl langfuse langfuse 10.42.1.0/24 scram-sha-256
```

This allows only the named database/role over SSL from jaguar's current Pod
subnet, still requiring a password. It does not isolate namespaces within that
subnet; dependency credentials and NetworkPolicies remain necessary. The
[PostgreSQL 16 HBA documentation](https://www.postgresql.org/docs/16/auth-pg-hba-conf.html)
defines first-match processing and SSL-only records. Do not add broad `all`,
`trust`, whole-cluster CIDRs or firewall openings to bypass the finding.

The [read-only preview](../../scripts/langfuse-preflight/preview_hba.py)
checked the file path, TLS setting, PostgreSQL major version, observed PodCIDR,
parser errors and preceding rules. It found 92 valid rules and no possible
earlier match for the proposed TLS connection. The candidate preserves the
existing file bytes and appends 53 bytes. An isolated PostgreSQL 16 parsed the
exact new line with TLS enabled and zero errors.

For an authorized HBA-only operation, refresh the PodCIDR and preview, and
bind the change to the reviewed current/candidate SHA-256 values. Preserve a
protected rollback copy and file ownership/mode before the atomic single-line
update. Check the candidate hash and `pg_hba_file_rules` before reloading only
PostgreSQL 16/main. Restore the original bytes if validation fails. If the
post-reload checks fail, restore the original bytes, reload and verify recovery
under the same approved window. The full database role also changes passwords,
grants and firewall rules and is outside the scope of this HBA correction.
Any repeat of the diagnostic Jobs needs a fresh baseline and a coordinated
window. The 30 November execution above records the later HBA change and reload.

### Verified S3 fixture

The initial signed PUT failed with HTTP 404. A bucket-location read returned
`NoSuchBucket` on the configured European endpoint. With subsequent operator
authorization, the existing EU2 storage received one private bucket,
`rbx-langfuse`, and one zero-byte object,
`_rbx-infra-preflight/readonly-empty-v1`. The bucket ACL grants access only to
the owner and there is no bucket policy. The exact client's signed HEAD
returned HTTP 200 with `Content-Length: 0`; an unauthenticated HEAD was
rejected with HTTP 401. A new sequential Pod run will test this access from
the intended network. Preserve the fixed fixture for that run.

## Measured baseline

On 29 November 2026, 17:35:59–17:40:59 São Paulo time, the observer collected
31 samples ten seconds apart. Each used one short local PostgreSQL 16 socket
connection as `postgres`, a verified read-only transaction and rollback. It
read system statistics only, never application rows or query text. The host
observer read `/proc` memory, CPU, disk and PSI counters.

[Sanitized evidence](../infra/evidence/langfuse-jaguar-baseline-20261129.json)
contains distributions, pseudonymous per-database counter deltas and raw/source
hashes. Raw database names remain in the private handoff directory.

| Metric | Observed |
| --- | --- |
| Available memory | minimum 21.392 GiB; median 21.409 GiB |
| Local `SELECT 1` | median 0.532 ms; sampled p95 5.966 ms; maximum 11.910 ms |
| Local socket connection | median 9.299 ms; p95 49.466 ms; maximum 68.355 ms |
| Other client connections | 88–91 of `max_connections=200` |
| Host non-idle CPU | median 4.779%; p95 7.144% |
| Memory full PSI avg10 | maximum 0% |
| I/O full PSI avg10 | maximum 0.22% |
| Whole-device disk await | p95 2.692 ms; maximum 10.885 ms |
| Active lock waiters / ungranted locks | zero throughout |
| Database coverage | 23 database statistics rows |
| New deadlocks / temporary bytes | zero in this window |

At most two clients were idle in transaction in any sample, and no client transaction exceeded five
minutes. This is not attribution to any particular application. PostgreSQL
`track_io_timing` was **off**; zero block timing counters are not proof of zero
I/O latency. Do not enable it or change configuration just to fill a chart.

This is a five-minute operational reference under existing activity, not a
daily peak profile, an application transaction benchmark, or a Pod-network
authentication test. The observer itself adds local connections and rollbacks
to `postgres` statistics; that database is marked in the evidence. Statistics
can lag activity, and resets/server restarts invalidate comparisons.

## Operational stop limits

The operator authorized defining these RBX guards from the observation. They
are conservative advancement/abort limits, not contractual service SLAs.
[`policy.py`](../../scripts/langfuse-preflight/policy.py) derives and evaluates
them without changing a workload or database.

| Signal | Stop advancing / interrupt the owned diagnostic |
| --- | --- |
| Available memory during execution | below 8 GiB immediately |
| Projected available memory before a stage | less than 8 GiB after its full incremental peak |
| Local `SELECT 1` | above 50 ms for three consecutive samples |
| Local socket connection | above 149 ms for three consecutive samples |
| Client connections | at least 150 for three samples; at least 170 immediately |
| Memory full PSI avg10 | at least 1% for three samples |
| I/O full PSI avg10 | at least 5% for three samples |
| CPU some PSI avg10 / non-idle CPU | at least 50% / 85% for three samples |
| Whole-device `sda` await | at least 25 ms for three samples |
| Active lock waiter / ungranted lock | present for three samples |
| Probe error, missing required telemetry or database restart | block immediately |

Three samples at ten-second cadence span about twenty seconds between first
and last. Reject stale samples (over twenty seconds), duplicate timestamps,
missing metrics and inadequate history. The baseline is valid for admission
for fifteen minutes after its end; refresh it before a later window. Do not
automatically rebase limits on a degraded host to make a test pass.

The latency guards apply to **the same local observer**, not to the total
network/TLS timing of a Pod client. They are computed as three times the sampled
p95 with a 50 ms query floor / 100 ms connection floor and caps of 250 / 500 ms.
The measured values yield 50 / 149 ms. Existing application timeouts remain
unchanged.

The full conservative memory scenario remains 2,560 MiB for the two new
application containers + 128 MiB for one diagnostic + 512 MiB incremental backup
peak. It requires **11.125 GiB before starting** to retain 8 GiB. The measured
minimum would leave about 18.267 GiB under that scenario. This arithmetic is
not a promise about database peaks or image-pull CPU/I/O; continue observing
the host and keep the 8 GiB margin throughout.

One sequential diagnostic adds at most one PostgreSQL connection. The
[web-only rollout window](#web-only-rollout-window) records the later
calculation for the shipped web artifact, including old/new overlap.

The evaluator only reports reasons to stop. It is **not installed**, does not
pause Argo or kill application pods, and does not grant rollback authority. In
a later authorized window, stop the owned diagnostic, preserve receipts and
do not advance to sync when a guard trips. Any production recovery action
requires the operation's own authority.

### Executable guard commands

The first authorized live watch is the failed run recorded above. The following
commands describe the reviewed interface; they do not waive its remaining gates.

Use `policy.py summary RAW.jsonl BASELINE.json` to freeze a new complete
baseline. For a later authorized diagnostic window, the following commands
connect the same bounded observer to the guard. They only perform host/database
reads and write local receipts; they never create Jobs or change applications.
Run from the checked repository root, keep these private paths on the primary
SSD and use a new stop-file path per reviewed window:

```bash
set -o pipefail
python3 -I -B scripts/langfuse-preflight/collect.py --samples 31 \
  --output /PRIVATE/diagnostic-window.raw.jsonl |
  python3 -I -B scripts/langfuse-preflight/policy.py watch \
    --baseline /PRIVATE/BASELINE.json --stage diagnostic \
    --additional-connections 1 --expected-samples 31 \
    --stop-file /PRIVATE/diagnostic-window.stop.json
```

The collector uses only the established strict-host-key SSH route through
ThinkCentre to jaguar. Both SSH hops have keepalives, the local reader has a
twenty-second limit since the last complete record, and the owned remote observer has an overall
deadline. Local cleanup terminates only its owned SSH process, with a bounded
kill fallback. No unrelated remote process or workload is targeted.
Partial bytes without a complete sample never extend the sampling deadline.
The observer initializes CPU/disk deltas before its
first emitted sample. A known idle disk has null await and zero read/write
counters; an absent/invalid metric is not treated as an idle disk.

The reader validates **every** retained sample, including server identity,
finite/ranged values and cadence. Before the first `ready`, it subtracts the
declared stage peak and connection increment. `diagnostic` budgets 128 MiB plus
the 512 MiB backup increment; `deployment` also budgets the 2,560 MiB application
peak and requires the explicitly established pool increment. A deployment with
only 8.1 GiB before startup is rejected even though it is above the runtime
8 GiB floor.

`ready` is a twenty-second admission observation, not a reservation or execution
authorization. Start no stage from an expired ready observation. After admission,
the watcher uses actual runtime margins rather than subtracting the full peak
again. A new stage needs fresh observations and continuous supervision. The
optional `policy.py check --baseline ... --input COMPLETED.jsonl --stage ...
--additional-connections ... --stop-file ...` accepts only a complete successful
capture with the collector's completion receipt, contiguous sample indices,
valid samples and three fresh/cadenced final observations. It rejects an
explicit collection failure even after three healthy observations. It is an
admission cross-check, not a replacement for a running guard.

A failed probe, invalid history, stream silence over twenty seconds, missing
completion, projected-budget failure or threshold breach creates the local
stop marker and exits **78**. The marker is never cleared automatically and an
existing marker blocks reuse. A normal completion must match the declared
sample count, prove the SSH collector exited successfully, and be the final
record before EOF. Interrupting/killing the guard or a nonzero collector/reader exit
is not a successful watch. Do not start a later stage after guard completion;
start a new reviewed watch with current admission data instead.

## Exact diagnostic package

Sources are in [`scripts/langfuse-preflight`](../../scripts/langfuse-preflight/).
`snapshot.py --kubeconfig CONFIG --output SNAPSHOT.json` performs bounded raw
API GETs, preserving server list versions/completeness rather than an aggregated
kubectl List. It binds each active Pod to its ReplicaSet and Deployment by
controller UIDs and checks the service account, image, command, arguments and
environment sources against the observed Deployment generation. Mixed active
generations/configurations fail closed; a worker need not be Ready to prove
identity. It saves namespace UID, current workload identities/routes and
selectors, and native NetworkPolicies; it does not fetch Secret values or save
DSNs. Then `prepare.py --output-dir NEW_DIRECTORY --live-contract SNAPSHOT.json
--expected-namespace-uid FROZEN_UID` checks freshness, completeness, the expected
web Service, workload/dependency references and NetworkPolicy selector
equivalence, then writes one immutable script ConfigMap
and two **separate** Job files locally. It never invokes Kubernetes. Preparation
grants no execution authority; an approved window must run the profiles sequentially.
The explicit `--schema-only` mode used by offline CI needs no cluster snapshot
and produces **suspended** Jobs. It is not an execution-admitted package.

- Image: the existing `ghcr.io/rbxrobotica/comms-backup` artifact pinned to
  `sha256:3f5ddf6636672be688670d9fe9361697cd73a24775c264f02a30e51f96297248`.
  Registry metadata confirmed amd64 and UID 10001. The existing backup
  entrypoint is overridden explicitly with `/usr/bin/python3 -I -B
  /preflight/client.py --client-only`; no backup, web or worker entrypoint runs.
  CI tests the client in this exact image offline, without credentials, and
  verifies the PostgreSQL 16 client path. No new image is built or published.
- Both Jobs use the intended `langfuse` service account and original component
  labels on jaguar, with no service-account token, no PVC, a read-only root
  filesystem, no Linux capabilities and a 16 MiB scratch volume. Requests are
  50m/64 MiB and limits 200m/128 MiB. Hard Job deadline is 120 seconds, client
  deadline 45 seconds, and retries are disabled.
- Web labels also match the real web Service. A custom readiness gate remains
  false/missing, so the diagnostic cannot become a ready endpoint. Before
  creation, check every matching live Service rejects unready endpoints and
  confirm NetworkPolicies and service-account identity still match the frozen
  contract. Job ownership prevents ReplicaSet adoption. Remove the owned
  diagnostic objects and verify removal before proceeding to deployment.
- Only the existing PostgreSQL, ClickHouse, Redis and S3 dependency keys are
  referenced; no core encryption, SALT, NextAuth, owner/API-management key or
  Kubernetes token is used. Values never enter Git, command arguments or
  receipts. Errors expose safe categories/status codes, not response bodies,
  URLs, passwords or exception messages.

| Dependency | Fixed operation | Scope and transport |
| --- | --- | --- |
| PostgreSQL | read-only transaction, constant query, TLS check, rollback | Langfuse database/user; TLS required; this mode does not verify the certificate hostname |
| ClickHouse | authenticated HTTP GET of a constant expression proving the effective read-only mode | existing cluster HTTP endpoint; three-second client socket timeout; no URL settings or table reads |
| Redis | `AUTH`, `PING`, close | existing cluster TCP mode; no queue read/consume |
| Object storage | signed HTTPS `HEAD` of the fixed empty fixture | certificate verification; zero content download, write or delete |

The PostgreSQL diagnostic requires encryption and does not relax it to pass.
It is not a `verify-full` certificate deployment. ClickHouse and Redis retain
the current internal transport modes; the receipt does not claim end-to-end
encryption for them.

The exact fixture key is `_rbx-infra-preflight/readonly-empty-v1` in the
Langfuse bucket. Its zero-byte size was verified during the S3 follow-up.
The client fails if the fixture is absent, denied or nonempty and performs
only a HEAD. A successful HEAD does not prove backup resilience.

## Coordination and next execution boundary

Robson remains the owner of #437 admission. The Iteruno owner retains #438;
coordination was posted there and sent to the Robson chat. Their source and
authorization are not modified by this package. No overlapping jaguar operation
was reported by Robson before the original baseline. Host timer metadata did not list a
PgBackRest timer; listed APT/trim/backup timers had later next-run times. This
is not proof that backup/recovery coverage is complete.

Before requesting canary execution: freeze the generated artifacts and hashes,
refresh the host baseline and live selectors, verify the exact fixture, and
record a serialized window with the other fronts. Client preparation and host
measurement do not authorize Job creation or real Langfuse startup. Afterwards,
the [control-plane acceptance window](CONTROL-PLANE-STABILITY.md) and each
application's own gates still apply.

References: [PostgreSQL 16 statistics](https://www.postgresql.org/docs/16/monitoring-stats.html)
explain collection lag and optional I/O timing; [Kubernetes readiness gates](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-readiness-gate)
define missing custom conditions as false. Host-specific conclusions come from
the bound measurements, not those general documents.

## Web-only rollout window

**Default pool configuration failed admission.** At 12:36–12:41 BRT on
30 November, the read-only jaguar baseline sampled 84–91 client connections and at least
21.421 GiB available RAM. The sampled 24-hour memory minimum was 21.276 GiB.
PostgreSQL 16 had 200 total client slots, with three reserved for superusers.
The Langfuse login and database had unlimited connection settings. Twelve
connections on one catalog read belonged to the shared Langfuse login and
database. The earlier HBA window sampled up to 109 clients. Continuous
database-wide history and individual web and worker peaks remain unavailable.
See the
[baseline evidence and budget replay](../infra/evidence/langfuse-web-window-20261130.json).

### Connection budget and startup

The amd64 image digest serving web points to Langfuse 3.174.1 and Prisma
6.19.3. The source singleton uses a module-local static field in production.
The shipped standalone server registers the Prisma factory in eleven chunks
under four distinct module identifiers across its server and SSR runtimes.
Budget one pool per discovered module identity in the single configured
Node server process. Treat this as a conservative static model of the
inspected artifact. An observed application-wide maximum still needs an
isolated startup and traffic replay across those route groups.

The live Deployments supply the database fields individually with no
`DATABASE_ARGS` or URL override. The pinned Prisma connector uses
`physical CPUs × 2 + 1` per client by default. Using possible logical CPUs
as an upper input gives nine per pool on altaica and seventeen on jaguar. The
static budgets are 36 for old web and 68 for new web, or 104 for web during
overlap. The worker shares the database role and remains in the host
baseline. Keep its growth and restarts in the future admission budget. For
this draft, adding just the new web budget to the existing sampled load
projects 152–159 clients. The established guard rejected all 31 samples
against the sustained stop line of 150. Admission needs a projection strictly
below 150, with room for startup, the observer and any other authorized work.

The stock wrapper uses the same URL as `DIRECT_URL` when unset. It runs
Prisma cleanup and schema deployment sequentially before ClickHouse startup
and the Node runtime. The cleanup can delete specific migration ledger rows,
and schema deployment can make database changes. Check PostgreSQL and
ClickHouse migration ledgers and decide explicitly whether startup may run
these steps before booking. Document scope and rollback if they can write.
Recheck the rendered replica count, image digests and rolling strategy.
Count the old replica through termination and until its sessions drain.

### Web pool candidate verified in isolation

The draft sets the web-only `DATABASE_ARGS` to
`application_name=rbx-langfuse-web&connection_limit=4`. The pinned chart
renders one copy of that variable with no URL override. The worker and the
other 30 rendered objects retain their original configuration.

The exact web image ran against synthetic PostgreSQL 16.15, Redis and a
single-node ClickHouse in a temporary loopback-only network. Loading the
four distinct Prisma client objects from the shipped bundles and issuing
eight concurrent queries to each produced 32 backends in the uncapped
control and 16 with the limit. Both runs completed 32 queries without pool
timeouts. Queuing increased synthetic long-query p95 from 632 to 1,081 ms.
The seven-route HTTP trials completed 2,016 responses with HTTP 200,
including parallel traffic to both replicas. At 16-way burst concurrency,
p95 was 44.1 ms with the default and 48.0 ms with the cap. The overlap
reached 11 total web clients and the owned old web process drained its
PostgreSQL connections after SIGTERM. These results cover the synthetic
profile. Record live service latency before and during a later rollout.

Cold initialization applied the bundled PostgreSQL and ClickHouse
migrations. Warm startup with the old replica still running executed the
cleanup script, reported no pending PostgreSQL migrations, and returned
`no change` for ClickHouse. Both migration ledger signatures matched before
and after this warm start. Review the live migration ledgers and startup
authority separately, including the production ClickHouse topology. Check
the [isolated exercise and jaguar receipt](../infra/evidence/langfuse-web-pool-lab-20261130.json).

Use the same-snapshot PostgreSQL observer split by login. Count up to 36
sessions for the old web, nine for the unchanged single-pool worker on
altaica, and 16 for the capped web. Reserve two extra slots for the observer
and contingency. The resulting budget is `non-Langfuse sessions + 63`.
With the existing 150 stop line, admit at most 86 non-Langfuse clients.
The 12:59:35–13:04:35 BRT observation measured 67–74 non-Langfuse
connections and 12 from the shared login, with 21.426 GiB minimum
available memory. The modeled total reached 137 and the projection passed
all 31 samples. Refresh this observation at the actual window.
Confirm the worker still runs on altaica, the old/new revision counts match,
and any observed use of the shared role is covered by the model. Recalculate
if those inputs change. When using the existing incremental guard, subtract
only the minimum Langfuse session count verified in the same fresh baseline
and ready sample from 63. Retain the higher projection if either guard is
stricter. Continue to block if the combined model or a live stop condition
fails. Synthetic startup and sampled headroom support staging the proposal.
Window booking still depends on fresh admission and coordination.

Source bindings for the model are the
[pinned Langfuse web entrypoint](https://github.com/langfuse/langfuse/blob/1e3535e126fc918781f45753706ff0f576b12175/web/entrypoint.sh),
[Prisma web factory](https://github.com/langfuse/langfuse/blob/1e3535e126fc918781f45753706ff0f576b12175/packages/shared/src/db.ts)
and [pinned Prisma pool implementation](https://github.com/prisma/prisma-engines/blob/c2990dca591cba766e3b7ef5d9e8a84796e47ab7/quaint/src/pooled.rs).

### Sequence for an approved window

| Stage | Evidence and decision |
| --- | --- |
| T−20 minutes | Reserve one operation with named owners for #439, Robson #437 and Iteruno #438. Confirm the Robson hook has not started, Argo has no competing operation and jaguar has no overlapping database backup or maintenance. Bind the final PR head, chart, image digests, exact rendered diff and recovery revision. Take fresh direct readiness and etcd samples from all three peers, check canonical API 5xx coverage, and verify Argo comparison. The monitoring Application can auto-sync on merge. |
| T−8 minutes | Refresh the 31-sample jaguar baseline and recheck node readiness, taint, scheduler capacity, dependencies and peak connections. Preserve 11.125 GiB before admission and at least 8 GiB after the full modeled increment. Keep the existing 50 ms query and 149 ms connection guards. Record a fresh ready result from the existing policy using the reviewed connection increment. |
| T0 | Obtain the operation-specific approval for the frozen revision and sequence. After each authorized action, confirm the corresponding Argo operation and intended resources before advancing. Keep one rollout in flight. |
| Through startup and drain | Track web readiness, public health, application errors, PostgreSQL connections and locks, worker restarts and host pressure. Confirm the new Pod runs on jaguar and the old Pod and its sessions drain. Halt advancement for 150 clients over three 10-second samples, 170 immediately, less than 8 GiB available, a missing signal, an Argo/API error or a failing service guard. Preserve receipts and keep the healthy serving replica where possible. Any rollback has its own authorization. |
| At least 15 minutes after drain | Verify relief on altaica and sustained jaguar headroom. Complete the direct API, native etcd and canonical 5xx acceptance window on all three peers. End the reservation only after these checks and a fresh shared-capacity review. |

Robson acknowledged no conflict for preparation and kept #437 held. Iteruno
was notified on [#438](https://github.com/rbxrobotica/rbx-infra/pull/438#issuecomment-7283283041).
The preparation snapshot showed Iteruno `Synced/Healthy` with no active Argo
operation. Booking still requires both owners to confirm the same slot. The
earlier failed 15-minute direct API window remains the formal result. The
latest all-peer readiness snapshot and 15 minutes of healthy Prometheus
scrapes support proceeding with preparation.
