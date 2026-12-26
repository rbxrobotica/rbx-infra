# Local native etcd observation

During the 14:35–14:50 BRT preflight on 30 November, tiger returned
31 API readiness responses and only 18 native etcd samples. Successful
samples reported a leader. The API counters recorded at least two HTTP
500s and had scrape gaps. The loopback metrics reader timed out even
though the three API peers answered their direct probes. Prometheus had
no `etcd_server_has_leader` series from the existing scrape targets.

The later tiger sample recorded 95% CPU wait PSI over ten seconds. The
20-second attribution measured 1.49 cores for k3s, 0.62 across containerd
shims, 0.45 for containerd, and 0.29 for the Argo Workflows controller.
Observed CPU steal was zero and full I/O PSI was low. Journals recorded slow
read-only etcd applies and ReadIndex waits on multiple peers. The data show
contention and incomplete telemetry. They do not isolate a single workload,
k3s subsystem, or disk as the cause.

## Diagnosing lease read timeouts

On 1 December at 19:41 UTC, an altaica scrape registered 21 failed lease
reads. Host CPU wait PSI was about 86%, memory full PSI was about 18%,
and ClickHouse had the largest measured read throughput among pods on
that node. At 19:44 and 19:49 UTC tiger recorded lease read failures
while two-minute mean CPU use was about 14–16%, with no measured memory
stall. These measurements warrant comparing per-member persistence and
peer RTT alongside host pressure. The API and etcd error counters alone
do not identify the initiating process or prove disk saturation.

Use the native ReadIndex slow and failed counters with the WAL fsync,
backend commit, and per-peer RTT mean rules. Correlate their timestamps
with API GET and update errors for leases, CPU and memory PSI, and
reclaim and I/O signals. Mean rules require fresh probe data and positive
sample counts. A missing series means no usable measurement. Compare
member identifiers using read-only etcd status when mapping RTT.

The Langfuse web relocation in #439 is a separate, bounded mitigation
for altaica memory pressure. Keep PVC-backed workloads in place until
their storage and recovery are qualified. Reassess tiger's contention
and persistence timings before changing its workload placement or k3s
configuration.

## Tiger collector canary

The 1 December canary published only two complete observations in 15 ticks.
The other 13 stopped at about three seconds and published failure. In
separate read-only requests at 22:32–22:35 UTC, tiger established loopback
TCP in at most 13 ms. The first response byte took 1.01–2.66 s and the
remainder of the 211 kB response took at most 78 ms. Altaica and sumatrae
returned their similarly sized responses in under 0.55 s. The slow part
observed on tiger was waiting for the response to begin. CPU contention
was present, and the exact reason the handler took longer remains open.
At 22:37:24 UTC the candidate, run in memory as the collector user,
read all native samples in 4.29 seconds. The installed timer had just
published a timeout at 22:37:23 UTC. This qualifies the longer read
budget for a producer canary. The systemd update still needs its own test.

The producer has one six-second deadline for connect, response headers and
body combined. The systemd unit allows 15 seconds including startup,
parse, and atomic publication. Keep one request per tick and the 2 MiB
response cap. A failed tick publishes `probe_success=0` and
`rbx_etcd_local_probe_error{reason="..."} 1`. The reason distinguishes
connect, headers and body timeouts from HTTP status and invalid payloads.
No leader or latency samples survive a failure.

## API lease failures

Between 20:21:13 and 20:36:13 UTC, all scheduled direct API and etcd
checks passed. The canonical API counters still increased by seven HTTP
500s on tiger and three on altaica. Nine came from GETs of Leases. Both
servers recorded slow applies and waits for Raft agreement in the
corresponding scrape intervals. The audit log on tiger records Lease
updates but did not identify the sources of the failing GETs. This places
the errors on the etcd read path without identifying a failing disk,
network peer, or workload.

In a 70-second comparison around 22:40 UTC, the WAL fsync p99 fell within
histogram buckets with upper bounds of 128 ms on tiger and sumatrae and
64 ms on altaica. The backend commit p99 bucket ended at 256 ms on each
voter. These are bucket bounds from a short sample. The etcd directory,
container runtime, and kubelet shared the same local filesystem on each
voter. Peer RTT histograms had only four or five samples per peer,
and the send failure counters did not increase. This evidence warrants
measuring storage contention alongside CPU and memory pressure across
more error intervals.

The previous #444 placement canary did not clear the API gate. Repeating
that move requires new evidence that the controller's resource use can
account for the observed pressure. On altaica, validate the memory and
I/O pressure before considering the already scoped #439 placement. If
the collector is qualified, correlate per-voter ReadIndex, WAL, commit,
and RTT with the intervals that actually contain lease errors before
selecting an etcd or k3s change. Keep the API readiness limits independent
of the collector deadline. If storage latency remains high after the
load relief, qualify isolated etcd storage on one follower with its own
rollback and verified snapshot restore. Establish usable storage and
the effect on quorum before preparing a rollout.

## Staged rollout

1. Review and authorize `bootstrap/ansible/native-etcd-observation.yml`
   separately. Install on one inventory `k3s_server` peer as a canary,
   then verify the other two in sequence. It starts a one-minute systemd
   timer, which queries only `127.0.0.1:2381/metrics` and publishes
   allowlisted metrics to a dedicated textfile. This does not require an etcd
   credential, exposed listener or k3s restart.
2. On each of the three specific voters, confirm the file is fresh, readable
   by the node exporter and reflects both the success and leader fields.
   Failed reads replace the previous success and omit the leader value.
   Confirm a stale or absent file cannot satisfy the fresh-coverage rule.
   When updating tiger, apply only the producer play with `--limit tiger`
   in its own approved window. Compare 15 minutes of API and etcd health
   and the natural timer ticks before and after the update. If the timer
   stops refreshing or the added request budget worsens control-plane
   latency, restore the previous collector and service unit on tiger.
3. Reconcile the monitoring Application only after the three producers are
   verified. Its node-exporter DaemonSet receives the read-only mount and
   the current monitoring path picks up the metrics. Recheck existing
   node-exporter targets after the DaemonSet rollout. Fewer than three fresh
   observations pages after two minutes, including a completely absent
   series. The failure rule retains intermittent failures for the
   fifteen-minute window. The leader and CPU alerts cover separate signals.
4. Compare native sample duration and failures with persistence counters,
   API errors and host pressure. The one-minute gauge complements the
   direct 30-second, 15-minute preflight. Keep the rollout held when the
   direct gate has incomplete coverage or server errors.

If source collection proves costly, stop the timer under the operation's
own authority and revert the monitoring exposure. Retain the last receipt.
Application placement, k3s reservations, etcd tuning and quorum maintenance
remain separate operations. To qualify a workload relief canary, confirm
the candidate's actual CPU share, other owners' operations, and the
destination's host and scheduler headroom. Change one workload per window
and compare the same native and API thresholds afterwards.

References are the [K3s local metrics ports](https://docs.k3s.io/installation/requirements#local-ports)
and [etcd latency tuning](https://etcd.io/docs/v3.6/tuning/).
