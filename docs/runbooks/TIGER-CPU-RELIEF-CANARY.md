# Tiger API CPU relief canary

## Evidence

On 30 November, two one-minute checks of tiger's Kubernetes API returned
HTTP 500 at 19:24 and 19:29 São Paulo time. A local probe at 19:25 failed
both etcd readiness checks. Native etcd status and linearizable reads
passed on all three voters in all 16 scheduled samples. The members
agreed on the leader, sumatrae, in each sample. Prometheus recorded three
failed tiger API scrapes in the closing 15-minute window.

Logs around the two failures show repeated slow etcd operations and
ReadIndex waits, with operations taking up to 5.7 seconds. During the
same window tiger had at most about 11% CPU idle, zero observed CPU
steal, and less than 0.3% peak full I/O pressure. These samples support
CPU contention as a contributor. They do not establish which workload
caused the errors or exclude delays on remote peers.

The Argo Workflows controller was the largest measured pod CPU consumer
on tiger during that window, at up to 0.33 cores on a three-minute moving
rate. Its current request is 50m CPU and 128 MiB. The deployment has one
replica and uses Recreate. It has no volumes. The later Bengal snapshot
showed 30m CPU and 96 MiB already requested, a Ready node without
pressure, and the expected NoSchedule pilot taint. No unfinished
workflows were found in the cluster at that snapshot.

## Candidate

Move only the Argo Workflows controller to bengal for a controlled
canary. The selector and toleration bind it to that specific worker
under [ADR-0010](../adr/ADR-0010-bengal-ubuntu-2604-pilot.md). The cluster
workflows, managed namespace, permissions, image, resources, and node
taint retain their existing definitions. The controller's Recreate
strategy gives it a short interruption while the new pod starts. During
the canary, bengal is its only scheduling target. This concentrates
controller availability on the pilot host until the placement is
reverted or separately accepted.

The Argo Workflows Application uses manual sync. A merge can still
reconcile its Application object through the platform owner. Rollout,
rollback, and any action on another Application require separate
operator authorization.

## Acceptance and rollback

1. Reserve a slot with the owners of active cluster operations. Refresh
   the Robson and CMS operation state and the source controller's
   placement and CPU share. Confirm that no workflow is in flight or due
   to start during the interruption. Confirm that bengal is Ready, has
   the expected label and taint, has room for the controller's full
   500m CPU and 512 MiB limits, and has demonstrated healthy API and
   registry access. Leave the canary pending if any check fails.
2. Before changing the placement, record a comparable 15-minute
   baseline for per-node control-plane readiness, native etcd status and
   linearizable reads, canonical API scrape coverage and HTTP 5xx,
   tiger CPU pressure, and workload demand. Require all three APIs and
   etcd members to answer at the start. Keep unrelated changes out of
   the comparison.
3. After the separately authorized rollout, verify exactly one Ready
   controller on bengal with the expected image. Check reconciliation in
   the managed namespace and watch for API, credential, and scheduling
   errors. Roll back to the previous rendered controller deployment if
   the new controller is not Ready in five minutes, reconciliation
   regresses, a voter becomes unhealthy, or production workflow
   behavior regresses.
4. Re-measure after the old pod terminates. Record the actual CPU change
   without attributing improvements to the canary if background load
   changed materially. A successful controller relocation alone is
   insufficient to clear dependent rollouts. Require a fresh 15-minute
   window with zero failed direct API and native etcd checks, no new 5xx
   in the three canonical API series, and complete scrape coverage. If
   tiger's instability remains, stop this experiment and continue the
   diagnosis before planning any k3s or etcd change.
