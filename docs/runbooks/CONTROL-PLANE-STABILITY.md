# Control-plane stability: 29 November 2026

Status: **proposed mitigation, not deployed**. The operator authorized diagnosis,
coordination and a reviewable correction, with no production changes. This
document does not authorize a merge, sync, restart, drain or datastore maintenance.

## Evidence and interpretation

[Sanitized observations](../infra/evidence/control-plane-stability-20261129.json)
bind the measurements and private source hashes. Times below are São Paulo
(UTC-3). Observations used existing administrative SSH through ThinkCentre;
metrics and logs were inspected in place. No benchmark, stress workload, new
Pod/Job, database write, configuration change or service restart was performed.
Only allowlisted configuration settings and aggregate log statistics were exported.

At 16:25, altaica had 93.88 MiB available out of approximately 7,941 MiB.
Memory PSI full avg10 was 29.90%, kernel CPU was 74.06%, and measured disk reads
were 556.73 MiB/s. A second, five-second process/counter observation recorded
194,672 file-page refaults, 11,388 major faults and 251,525 pages scanned by
kswapd. Several processes were reading, including k3s. This establishes actual
reclaim pressure, rather than just a full scheduling budget; it does not identify
one application as the sole cause.

At 17:14, altaica had recovered to 602.71 MiB available, but memory full PSI
avg10 was still 1.09% (avg300 2.73%). Tiger and sumatrae had approximately
2.3 GiB available without memory pressure in those samples. CPU contention and
datastore I/O delays were also observed on those hosts. The mitigation below
therefore **cannot promise to eliminate every source of API latency**.

Native etcd metrics were available on tiger and sumatrae at 16:25 and on all
three at 17:14. Altaica's first metric request timed out; that sample is missing,
not healthy. At 16:25, recent WAL fsync means were 15.13 ms on tiger (18 samples)
and 110.14 ms on sumatrae (30 samples). These short intervals are not long-term
percentiles. The datastore file was about 65 MiB, and the available metrics
reported a 2 GiB quota: there is no evidence here of quota exhaustion.

The bounded journal scans stop at 1,600 entries. Their slow-request counts and
maximum durations prove that delays occurred, but are not complete incident
rates and cannot be compared as equal-duration windows. ReadIndex delays and
peer timing alone do not distinguish network latency from a stalled peer.

Robson's separate coordinator reproduced API HTTP 500/504 errors and a failed
etcd readiness check, followed by recovery. The old daemon remained Ready;
the migration hook remained Pending on altaica. The placement PR #437 stays
draft at `93170e4`; a successful SQL probe or a Ready node does not clear the API
stability gate. The active Iteruno writer has its own scheduling worktree;
this change does not modify Iteruno or its authorization.

## Follow-up at 07:46–07:52 BRT on 30 November

The [follow-up receipts](../infra/evidence/control-plane-followup-20261130.json)
bind the host counters, Kubernetes inventory and canonical Prometheus series.
Altaica had 567 MiB available out of 7,941 MiB in the host sample. Over 15.6
seconds its kernel scanned 87,155 pages in kswapd, refaulted 61,642 file pages
and recorded 6,366 major faults. The six-hour Prometheus window reached 1.63%
available RAM and 23.55% full memory PSI over a one-minute rate interval.
This is real reclaim pressure. The larger current working sets include bitcoind
(1,392 MiB, PVC-backed), Langfuse web (about 613 MiB) and ClickHouse (589 MiB,
PVC-backed). Moving one web replica leaves the stateful services and their
local volume dependencies intact.

Tiger's five observed API 500s in the overnight window were on GETs for liveness,
readiness and leases. The Prometheus operation breakdown is extrapolated and
the canonical scrape fell below three successful peers in four of 61 points.
In the morning snapshot tiger retained 2,429 MiB available, zero observed
reclaim and 94.82% CPU PSI some over ten seconds. Its GET/LIST p99 from
Prometheus was about 3.14 seconds over 15 minutes. Bounded logs showed slow
etcd read-only operations and ReadIndex waits on several peers. This identifies
a degraded API/storage path alongside CPU contention. It does not isolate a
single disk, remote peer, CPU workload or Robson as the cause. The Robson hook
was still unscheduled and the prior Argo operation ended with a comparison
timeout. Iteruno was synced and healthy with no concurrent operation observed.
Journal counts are capped in the evidence and should not be read as rates.

## First mitigation: move only Langfuse web

Web and worker together used about 998 MiB on altaica at the first scrape,
with **no CPU or memory requests**. Observed 24-hour working-set maxima were
651.45 MiB and 461.59 MiB; sampled CPU p95 was 55m and 133m. Scraped samples do
not bound unsampled startup peaks. The web container also recorded an earlier
OOM and the worker had 219 restarts with last reason `Error`; the worker's
restart cause is not established by this pressure diagnosis.

On 1 December at 19:35 UTC, altaica recorded a lease read error with
3.7% of memory available, memory full PSI of about 16%, and I/O full
PSI of about 9%. At 19:41 UTC the API counter advanced by 21 failed
lease GETs, with memory full PSI near 18%. ClickHouse was the busiest
measured pod for disk reads at that point, about 51 MiB/s. Langfuse web
had a working set of 624 MiB at 19:41 and 634 MiB at 19:56. The draft
therefore retains its web-only relocation to create physical memory
headroom. The measurements do not assign the reads or the API failures
to web. Keep ClickHouse and all PVCs in place.

For the web window, record comparable 15-minute before and after values
for available RAM, memory and I/O full PSI, ClickHouse read throughput,
API server errors and the native etcd readings on each peer. Record
changes in workload volume and wait for the old web pod to leave.
Require the existing jaguar connection, memory and startup checks
before a rollout. If memory improves while lease errors recur, preserve
the distinction and continue with per-peer datastore diagnostics in
[#441](https://github.com/rbxrobotica/rbx-infra/pull/441).

The older two-component estimate is historical. The current worker has 437
restarts and Kubernetes recorded liveness connection refusals and kills.
The latest previous-container log was empty. Establish why the worker does
not listen and qualify its behavior separately before proposing its relocation.
Moving it now would combine a restart problem with the web placement test.

Prepare one Deployment change in
[`gitops/app-of-apps/langfuse.yml`](../../gitops/app-of-apps/langfuse.yml):

| Component | Destination | Requests | Limits |
| --- | --- | --- | --- |
| web | jaguar | 200m CPU, 768 MiB | 1 CPU, 1,536 MiB |

The exact analytics taint toleration is scoped to web, which has no PVC.
Image `3.174.1`, chart `1.5.31`, replica count, rolling strategy and probes stay
as deployed. The draft adds a web-only Prisma pool limit and session label.
Worker, ClickHouse, ZooKeeper, Redis, volumes and Secret references retain
their deployed settings.

The pinned chart renders 31 objects. The diff changes only the web
Deployment's selector, toleration, resource budget and pool argument. CI validates
the rendered contracts with
[`scripts/validate-langfuse-placement.py`](../../scripts/validate-langfuse-placement.py).

The verified jaguar node-exporter identity gave a 24-hour minimum of 21.276
GiB available in the sampled series. The proposal adds 200m / 768 MiB of
declared requests. Refresh current Pod requests and actual backup overlap
before any rollout. Jaguar hosts production databases outside Kubernetes.
Preserve at least 8 GiB **after peak additional load**. The single 1,536 MiB
web limit plus a 128 MiB diagnostic and 512 MiB backup peak would require
10.125 GiB upfront. The existing deployment guard retains 11.125 GiB as a
conservative gate for now. Require a known web connection-pool peak, account
for old/new overlap, and verify fresh host and database telemetry.

The 30 November [web-only window](LANGFUSE-DEPENDENCY-PREFLIGHT.md#web-only-rollout-window)
found four distinct Prisma clients in the shipped web image. The default
pool-size model projected 152–159 connections against the 150 sustained guard.
The isolated exercise verified the cap at 16 web connections across all four
clients. The proposed rollout still requires a fresh same-snapshot
connection budget, live migration review and coordinated API/etcd preflight.

Before admission, record the database's baseline latency and the database
owner's numerical abort thresholds for latency, CPU and I/O pressure. An
unfilled threshold or missing metric blocks the window; this proposal does
not invent a safe latency budget for all databases from one host snapshot.

Moving web targets about 0.6 GiB of observed physical working set on altaica.
Measure the actual change after the previous replica is gone. The current
container has zero requests, so this releases no declared scheduler capacity.
Tiger's placement for the Robson hook remains a separate proposal and should
remain held while CPU/etcd behavior and the API acceptance window are red.

## Remaining gates and staged execution

These are requirements for a later, explicitly authorized production window.
No item below is recorded as executed by this proposal.

1. Coordinate the window with Robson and the active Iteruno owner. Record the
   exact infrastructure commit, affected Applications and baseline receipts.
   This PR also changes monitoring values: the monitoring Application uses
   auto-sync, so **merging can apply those rules**. Langfuse remains manual-sync.
2. Recheck jaguar Ready, the exact taint, host headroom/pressure, current Pod and
   host workloads, backup concurrency and the external database budget. Abort
   if projected post-peak available RAM is below 8 GiB, observed RAM crosses
   that margin, agreed database/pressure thresholds are exceeded, telemetry is
   missing, or another maintenance operation conflicts. Do not automatically
   use bengal or tiger as a fallback.
3. Qualify DNS, network policy and access from the intended jaguar Pod network
   to PostgreSQL, ClickHouse, Redis and object storage using the existing
   application identities. Host TCP success alone is not authenticated Pod
   access. Repository HBA intent includes k3s agents, but is not proof of live
   HBA rules or of application access. Creating a canary is a production change
   and needs its own explicit authorization. Use the diagnostic contract below,
   not the web entrypoint or a running Langfuse worker.
4. Require the operator's exact merge/sync authorization. Keep resources,
   image versions and dependency manifests frozen. A normal web startup can
   run its existing initialization: do not treat a relocation as a guarantee
   that the application makes no database writes.
5. Observe web readiness, Langfuse API behavior, dependency errors, database
   latency and jaguar headroom as the old web replica leaves altaica. Check
   concurrent worker restart/backlog readings as service context. Stop if the
   change consumes the database margin or causes a regression.
6. After the change, collect at least 15 minutes at a bounded cadence (for
   example every 30 seconds) from **each existing API endpoint**: `/readyz`,
   representative object GET/LIST latency and fresh API 5xx counters. Require
   no failed readiness sample or new server errors in that acceptance window,
   no sustained memory stalls and sufficient observed memory headroom. Include
   native etcd latency samples and counts; missing telemetry blocks acceptance.
   A green sample between failures does not reset the incident to healthy.
7. If latency remains, keep Robson held and investigate measured CPU/I/O and
   host/network contention separately. Datastore parameter changes, compaction,
   defragmentation, membership changes, broad upgrades and reboots are outside
   this mitigation. Do not increase application timeouts to hide the symptom.
8. Only after the API gate passes, ask the Robson coordinator to refresh its
   SQL, scheduler and replacement-daemon capacity gates on the exact hook PR.
   Merge/sync of #437 and any migration execution require direct operator
   authorization in the Robson chat.

### Dependency diagnostic contract

The [dependency package and measured database baseline](LANGFUSE-DEPENDENCY-PREFLIGHT.md)
provide the exact client, pinned image, local manifest renderer and numerical
stop limits. The restricted HBA rule was applied and reloaded on 30 November
without restarting PostgreSQL. The corrected clients then verified all four
dependencies from jaguar. This closes the dependency connectivity check for
the tested profiles. API stability and the application pool budget still gate
the proposed relocation.

The 30 November observation from 00:11:56 to 00:26:56 BRT did not pass.
The direct readiness counts were 26/31 on altaica, 30/31 on tiger and
31/31 on sumatrae. Prometheus captured at least 24 new 5xx on altaica and
five on tiger, with scrape or counter coverage gaps on both. Native etcd
samples were incomplete on those two peers. Altaica reached 197 MiB of
available memory and 20.12% full memory PSI in a ten-second window.
The full [operation and peer receipts](../infra/evidence/langfuse-hba-window-20261130.json)
record the observed health separately from dependency connectivity.

- Run two sequential bounded diagnostic Jobs on jaguar, one exercising each
  component identity. Use namespace `langfuse`, service account `langfuse`,
  `automountServiceAccountToken: false`, the exact analytics toleration and no
  PVC. Each client requests 50m/64 MiB and is limited to 200m/128 MiB, with
  `activeDeadlineSeconds: 120`, `backoffLimit: 0` and `restartPolicy: Never`.
  Budget that limit in the peak calculation whenever a client overlaps another
  step. Use a reviewed client-only command, never the application entrypoint.
- The observed policy labels are `app.kubernetes.io/name=langfuse`,
  `app.kubernetes.io/instance=langfuse`, `app.kubernetes.io/component=web|worker`
  and `app=web|worker`. Recheck live NetworkPolicies and selectors before using
  them. A web-labelled client also matches the real web Service: keep it
  permanently unready with a custom readiness gate that has no Ready=True
  condition, and verify no matching Service publishes unready addresses. Abort
  if it could receive application traffic. Job ownership must prevent existing
  ReplicaSets from adopting the diagnostic Pod.
- Reference only existing dependency keys: `langfuse-postgresql-auth/password`,
  `langfuse-clickhouse-auth/password`, `langfuse-redis-auth/password`, and
  `langfuse-s3-auth/{accessKeyId,secretAccessKey}`. Do not mount core encryption,
  SALT or NextAuth keys, export values, grant new database privileges or broaden
  network rules. Existing dependency credentials are not newly restricted by
  this proposal; the reviewed command must be strictly read-only.
- Connect with the intended database/user, execute a read-only transaction with
  `SELECT 1` and `ROLLBACK`; authenticate to ClickHouse and verify its read-only GET mode,
  Redis for `PING`, and object storage for `HEAD` of a preapproved non-sensitive
  existing test object. Do not fetch document content, consume queues, write
  objects or initialize schemas. Preserve existing TLS verification; do not
  change authentication/TLS policy to pass a probe.
- Report only status, duration, sanitized error class and source bindings.
  Abort on authorization failures or pressure/latency thresholds. Remove and
  verify removal of the owned diagnostic Jobs/Pods before the deployment stage;
  do not delete application resources or credentials. Keep diagnostic and real
  application-startup receipts separate.

### Joint budget for Robson and Iteruno

At 17:21 BRT, tiger had 470m CPU / 1,847 MiB free by declared requests, with
one existing Iteruno replica already counted. Conservatively budget 350m /
576 MiB for Robson's hook plus a possible replacement daemon, and 20m / 24 MiB
for one additional Iteruno replica or terminating overlap. That leaves **100m /
1,247 MiB**. These are not scheduler reservations or a physical CPU guarantee.
The CPU margin is narrow and is not a qualified permanent operating model.

Keep #437 (Robson), #438 (Iteruno) and this mitigation separate. Iteruno's
`maxSurge: 0` / `maxUnavailable: 1` avoids requesting a third desired replica,
but terminating overlap and node-failure placement still need accounting.
With both eligible nodes, #438 is intended to spread across tiger and bengal;
it does not qualify bengal for arbitrary production workloads. Do not assume
cordon alone removes a topology-spread domain without testing that mode.

The proposed web placement adds nothing to tiger's budget. First qualify
the pressure mitigation and API/Argo comparison stability, then serialize each
authorized application rollout, refreshing the shared budget between them.
Concurrent changes invalidate attributing an improvement solely to Langfuse.
The Iteruno owner retains its worktree and authorization; this front changes
no Iteruno manifests and does not override another chat's authority.

Rollback requires its own authorized GitOps change. Check capacity before
reverting a node selector: returning web to altaica can
restore the original pressure. Preserve all PVCs, application credentials and
the healthy Robson daemon. A failing new Langfuse replica normally leaves its
old replica serving under the unchanged rolling strategy; still check the
actual controller state before deciding what to do.

## Detection and reproducibility

Keep the existing 15% memory warning. The proposed monitoring change adds a
10% memory critical alert (two minutes), full memory PSI above 5% over five
minutes (one minute pending), fresh API 5xx errors (one minute pending), and
fewer than three successful canonical API scrapes for two minutes.
Node-exporter pressure metrics were observed on all five nodes. API errors use
the canonical `job=apiserver` scrape on `:6443`. The coverage rule counts
successful distinct instances and handles completely missing series; duplicate
scrapes and `:10250` do not satisfy the expected three peers. The two-minute
alert identifies sustained loss; any missing sample still blocks a timed
rollout acceptance. Synthetic cases cover down, absent, recovered and duplicate
scrapes.

The repository's container test launcher was blocked by local rootless
`newuidmap` permissions. Equivalent extraction, rule checks and tests passed
using native promtool **3.0.1**, with the official archive SHA-256 verified.
No Podman migration/reset was performed. Alert delivery and actual adoption
of these rules still require verification after an authorized deployment.

Etcd's [performance guide](https://etcd.io/docs/v3.5/op-guide/performance/)
describes network round trips and storage sync latency as important bounds;
its [hardware guidance](https://etcd.io/docs/v3.5/op-guide/hardware/) warns about
contention with colocated workloads. Those explain the investigation strategy;
the host-specific conclusions above come from the attached observations.

Longer term, continue the [reliability plan](../PLAN-rbx-infra-reliability-2026-10-18.md):
qualify production workers, reserve control-plane resources only after load
fits, and keep independent monitoring and recoverable backups. This temporary
placement adds no provider or failure-domain independence.
