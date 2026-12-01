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
