# Robson migration-hook placement: tiger qualification

The [December admission record](2026-12-11-robson-december-tiger-admission.md) supersedes the release identity and sync policy below. This record preserves the November observations.

2026-11-29. Scope: revalidate the existing cluster and prepare a temporary
GitOps placement change without changing production. This resilience workstream
is the sole writer of the proposal, coordinated with the existing Robson
session. Merge, sync and migration execution require the operator's separate
production authorization in that session.

## Proposed change and exact source

Base: `88ddbdb4dfc161daa2d8f8100b126286d6eb3be5`. Robson release:
`3fa7645ddf716dd9e36e98d42e2444a3c8a2ba85`, image tag `sha-3fa7645d`.
Change only the migration Job's hostname selector from `altaica` to `tiger`,
with an updated explanation. Preserve its `100m / 64Mi` requests,
`1000m / 128Mi` limits, commands, SQLx checks, image transformer, hook lifecycle
and sync wave. The daemon stays one replica with `Recreate`, `250m / 512Mi`
requests and its existing toleration. No migration or application code changes.

The old comment referred to the earlier 20/40-ms migration budgets. The exact
release's M38 settings now install 1-second statement and idle-transaction
timeouts, a 200-ms lock timeout and a 15-second apply deadline; connection and
advisory-lock acquisition are bounded separately at five seconds. Qualification
must use those current settings, not the historical comment as its contract.

## Current evidence

Sanitized observations and source bindings are in the
[qualification receipt](2026-11-29-robson-hook-tiger-qualification.json).
Full private receipts remain in the task's protected handoff directory; no
credential, raw Secret, private endpoint or workload environment is versioned.

The 15:25 and 15:42 BRT scheduler observations counted actual nonterminal assigned Pods,
including init-container peaks, native sidecars and overhead through the
existing capacity helper. It found no unsupported Pod budgets.

| Resource | altaica | tiger |
| --- | ---: | ---: |
| Allocatable CPU | 4,000m | 4,000m |
| CPU requests already assigned | 3,940m | 3,550m |
| Free CPU requests | 60m | 450m |
| Free memory requests | 41.19 MiB | 1,719.18 MiB |
| Hook plus daemon requested together | 350m / 576 MiB | 350m / 576 MiB |
| Margin after both | Does not fit | 100m / 1,143.18 MiB |

The overlap check deliberately retains the old daemon's allocation on sumatrae.
Tiger also had 65 of 110 Pod slots occupied, no scheduling taint, no cordon,
Ready=True and the pressure conditions False. This is a point-in-time fit,
not a capacity reservation. The CPU margin is narrow and must be rechecked
immediately before the authorized operation.

A read-only host observation at 15:42 BRT found 2,384.37 MiB MemAvailable,
zero memory PSI averages and 51.49 GiB available on the k3s filesystem.
These are short observations, not sustained-load or image-pull acceptance.
The earlier Prometheus observation found an altaica one-hour minimum of only
55.25 MiB MemAvailable, reinforcing the separate capacity-risk follow-up.

The daemon has no hostname selector. This proposal proves an available
candidate location for it; it does not force its next placement onto tiger.
`Recreate` releases the old pod first, so observe the replacement's actual
placement, resources, readiness and startup rather than assuming they follow
the hook's selector.

The existing frontend Pod on tiger resolved the PostgreSQL Service correctly
and received a valid PostgreSQL SSL-capability reply over its Pod-network
route. This used no database credential and created no Pod or Job. It proves
DNS, TCP and protocol reachability, not authenticated SQL latency or migration
execution.

The authenticated administrative probe completed 150 fixed `SELECT 1` calls
inside `BEGIN READ ONLY`, verified the 1-second statement/idle bounds and
200-ms lock bound, and rolled back. It used the existing Robson credential in
RAM/stdin through ThinkCentre and an SSH TCP forwarding channel from tiger to
the existing Service. It wrote no credential file, created no production Pod
or Job, and stopped its owned forwarder.

This measurement includes ThinkCentre-to-tiger transit: median 305.72 ms,
p95 455.55 ms and maximum 964.83 ms. It is not tiger-local SQL latency.
Initial forwarded attempts exhausted a five-second connection budget before
SQL. A separately recorded diagnostic allowed 15 seconds for the administrative
connection and connected in 5.26 seconds; the production application's
five-second connection limit remains unchanged and **unqualified by this
route**. The successful read-only transaction does not retroactively pass the
failed attempts or prove migration execution under the Job's limits.

The three read-only API readiness samples passed. Separately, Argo retained
an Error operation after five retries with a ComparisonError/API timeout.
That historical terminal error is not the scheduler's FailedScheduling event
and is not erased by successful readiness queries. A new comparison and its
actual duration need to be observed during the authorized rollout.
The later application read at 15:43 BRT reported reconciliation at 15:40 BRT,
with the failed last operation retained as a SyncError condition. Preserve
that distinction rather than treating the old operation error as a new
readiness failure or claiming that its cause has been resolved.

## Remaining production admission gates

- Qualify the actual Pod's five-second connection budget and tiger-local
  timing, or explicitly review that remaining gate before an authorized
  controlled hook run. The forwarded read-only SQL result is narrower evidence,
  not production admission or proof of the complete migration path.
- Recheck tiger's requests, Pod slots, taints, conditions and physical memory;
  confirm the hook and replacement daemon still fit without changing requests.
- Confirm API comparison is responsive and coordinate the exact reviewed GitOps
  commit with the Robson operator. Automated sync is enabled: merging the
  proposal can itself initiate production changes.
- Observe the Job completing, Argo Synced/Healthy, the expected image/digest,
  one new Ready daemon, its restart count and the health/readiness/status
  endpoints. The Robson session owns functional acceptance and execution gates.

## Follow-up outside this temporary change

Qualify at least two eligible nodes with a preference for the best database
path, and prove deploy/maintenance headroom. Audit the largest altaica requests,
actual memory peaks and local-volume constraints before moving stateful loads
or buying capacity. Preserve the maintenance, OS-pilot and analytics taints;
this incident does not authorize relaxing those other placement boundaries.

## Reversal and ownership

Reverting the hostname selector restores the previous GitOps configuration,
but altaica is still unable to fit the hook in these observations; reversal
does not create capacity or complete the rollout. It is not a database rollback.
Before replacing or deleting any hook during an authorized recovery, the Robson
operator must inspect whether it is still pending or has begun migration work.
Preserve the hook-before-daemon gate and that session's existing application
recovery procedure. This proposal does not authorize a fallback that bypasses
the hook, reduces requests or starts another trading daemon.
