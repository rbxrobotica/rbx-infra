# Tiger CPU and etcd admission checks

Use this procedure to decide whether there is a safe change window. No step authorizes a release, database operation or maintenance action.

## Distinguish the pressures

1. Sample each voter over the same interval. Compare process user and system CPU deltas with the systemd service cgroup. The service also charges containerd and its shims. Do not add the group to its own components or count identical process metrics from multiple exporters twice. Check task restarts, CPU quota, throttling, PSI, steal and available memory.
2. Compare request rates and watch traffic per API instance with kubelet runtime operations, probe errors and pod counts. A readiness check using [exec](https://kubernetes.io/docs/concepts/workloads/pods/probes/) creates processes. Compare the configured cadence with measured exec_sync traffic. The shim CPU of a pod includes work other than probes.
3. Compare increments of cumulative etcd WAL fsync and backend commit histograms, slow applies, slow reads, leader term, failed proposals and peer RTTs. Report p99 buckets as ranges and reject resets. The [etcd FAQ](https://etcd.io/docs/v3.6/faq/) uses WAL p99 below 10 ms and commit p99 below 25 ms as diagnostic references. Guest scheduling delays and storage latency can both inflate these durations. Neither timeouts nor pressure alone identify a faulty disk.
4. Keep raw evidence private. Record only aggregate counters, time bounds and observations, without requests, credentials, pod IDs, audit contents or database data.

## Current workload decision

- Freeze competing releases and new development tests during admission. Keep the existing manual application policy. Track the three voters separately for 15 consecutive minutes, including the start and end. Require successful direct API readiness, Raft status and linearizable reads, a consistent leader and term, complete telemetry, no API 5xx and no etcd request errors. Any gap, timeout, counter reset or new operation holds the window. A fresh green sample alone cannot release it.
- If the admission check fails, keep the current release. Avoid simultaneous placement changes, forced eviction, defragmentation, changes to timeouts, CPU limits or etcd membership. Escalate sustained stalls with timestamped host and voter evidence. Do not disable probes to make the window pass.
- If the gate passes, prioritize the approved workload window. Check the migration job fits on its selected node and the replacement daemon fits after Recreate on a tolerated node. Do not rely on a projected placement or reserved CPU being physically idle.
- For a separate stateless placement trial (proposal #486), qualify the worker, pull path and service routing first. Require explicit authorization for the change and rollback. Check the old and new instances, both HTTPS origins, unchanged catalog API and the actual release of requests on Tiger. If the console stays on Tiger, record zero relief. Hold on a failed pull, failed readiness, routing error, lost endpoint, restart or control-plane regression. Recover via a separately authorized Git revert and verify the old service. Measure another full 15 minutes after convergence before considering any unrelated change.
- A development environment with an expired TTL label may still hold unique data. Confirm ownership, active test sessions and the need for every volume. A [temporary volume](https://kubernetes.io/docs/concepts/storage/volumes/#emptydir) is lost when its Pod is removed. Recreating a template or scaling up again cannot recover those bytes. Leave the instance untouched unless the owner explicitly releases its contents or a separate recovery has been tested, and exact maintenance is authorized. Never run bulk expiry.

## New PostgreSQL test environments

The [test template](../../apps/dev-sandboxes/robson-pg-recovery/postgres.yml) checks readiness every 10 seconds with three consecutive failures. Previously it checked every three seconds with ten failures. Liveness is unchanged. In steady state, the combined cadence drops from 26 to 12 exec calls per minute per replica. The nominal failure budget remains 30 seconds. Actual detection and recovery timing varies with scheduling and probe completion. Allow for up to seven additional seconds between normal readiness checks. Kubernetes may check unready containers more often.

The [launcher](../../scripts/dev-sandbox.sh) requires a fresh namespace. A collision or creation error stops it before it can relabel a namespace or apply a replacement template. Use a distinct ID for a new environment. Treat the 24-hour label as a review reminder. The launcher has no automatic cleanup. Do not apply this change to an existing test database.

Validate the first separately approved, fresh sandbox against the existing startup wait and integration suite. Compare the successful probe rate, timeouts and restarts for that one instance. Revert the template for future launches if readiness regresses. Keep namespace protection. This change provides no immediate capacity on an existing node.

Offline test from the repository root

```sh
python3 -B -m unittest discover -s scripts/tests -p 'test_dev_sandbox_probes.py' -v
```
