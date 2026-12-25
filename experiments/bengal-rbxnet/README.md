# Bengal qualification and RBXNet relocation

Review material only. No Argo Application targets this directory. Keep the worker trial, the IRC move and the workbench retirement in separate windows. No step here authorizes a cutover, a credential change, a database operation or a node join.

## 1. Bengal and the catalog trial

Use the [pilot criteria](../../docs/adr/ADR-0010-bengal-ubuntu-2604-pilot.md). Keep the existing NoSchedule taint. Check reboot status, boot network readiness, clock, firewall, kernel, AppArmor, the container runtime and fleet monitoring. Recheck scheduling requests, pod slots, current image digest, exit history and fallback room. A successful request from the VM tests the host path. The new pod must independently demonstrate private registry access, DNS and routing.

The [preview](catalog-probe.yaml.example) has no live reference. It proposes a narrow NetworkPolicy and a [suspended Job](https://kubernetes.io/docs/concepts/workloads/controllers/job/). The pinned digest was cross-checked with the running console and its container runtime. Re-pin if the reviewed image changes. The Job overrides the entrypoint, uses the image's Node runtime as an HTTP client, makes one GET to the existing console readiness path and never listens for user traffic. It has no application credential mount or service account token. The kubelet uses the existing registry reference. Normal DNS and HTTP success prove neither a full application startup nor fresh layer transfer on a warm cache.

Before a separately reviewed trial:

1. Require 15 continuous minutes of API and etcd health on every voter, without 5xx, failed scrapes, coverage gaps, changed leaders or concurrent releases. Recheck immediately before advancing. Coordinate around protected application windows.
2. Verify the live Service selectors, no other matching resources, actual DNS provider and policy enforcement. Require working default isolation for this pod before permitting execution. [NetworkPolicies are additive](https://kubernetes.io/docs/concepts/services-networking/network-policies/). A broader matching allow rule, unverified CNI enforcement, unexpected Service NAT behavior or a different DNS target blocks this trial. The file alone cannot establish isolation.
3. Review the exact render separately. Admit policy before any pod. Keep the Job suspended until authorized. Check the actual node, pull events, digest, exit code, positive DNS and HTTP evidence and no endpoint membership. Never retry blindly. Stop on any error, missed deadline or control plane regression. Retain a sanitized receipt before cleanup and remove only the dedicated trial resources under the cleanup approval.
4. Repeat the 15-minute observation. Consider [the console-only trial](https://github.com/rbxrobotica/rbx-infra/pull/486) in its own authorized window. A successful probe does not release the application. Keep the [two-worker design](https://github.com/rbxrobotica/rbx-infra/pull/491) separate.

## 2. Private IRC migration

Keep the durable private service on a dedicated host outside the execution lab and Kubernetes control plane. Prefer an independent provider and recovery route. Keep the disaster recovery lab available for recovery. Require a named destination, verified ownership and SSH host identity, supported runtime, tested emergency access and off-provider encrypted storage before scheduling. Measure the full data and growth on the source. Include simultaneous staging, recovery and rollback copies when sizing disk. Reserve CPU and RAM from observed peaks with operating-system headroom. Do not infer capacity from the database file alone.

| Boundary | Capture and preserve | Verify independently |
|---|---|---|
| Ergo | Full bind source, Compose and environment, immutable image identity, account store, registered channels, history and remaining sidecars, configuration and TLS identity | A clean isolated restore, founder and ordinary-client permissions, restricted rooms, older and recent history witnesses, expected identity and certificate |
| ZNC | Separate encrypted bundle, immutable image digest even for a floating tag, configuration, users, modules and certificate | Separate disposition and owner. No upstream connections during recovery. Never bring public-network credentials into private Ergo by default |
| Clients | Each station's tunnel target, existing local endpoints, separately issued accounts, trust pins, reconnection and monitoring | Both stations and recovery helpers, using a dedicated alias with an independently verified pin. Never silently replace Corbetti's host key |
| Integrations | Inventory the adapter, its owner, credentials and any independent mailbox store | Confirm baseline failures, recovery behavior and restricted access. No live dispatch, mailbox replay, shared identity or copied workbench credentials |

### Rehearsal and cutover gates

1. Capture the current loopback bindings. Preserve that boundary with host firewall checks and independent negative access checks. Do not enable mesh, public ports, DNS or certificate changes as a side effect. Keep an independent coordination channel. Confirm the [room history policy](../../infra/irc/docs/ROOMS-AND-HISTORY.md) and separate encrypted archive retention with the owner.
2. The repository's [Ergo](../../infra/irc/scripts/backup-ergo.sh) and [ZNC](../../infra/irc/scripts/backup-znc.sh) helpers stop services and leave local archives. They are unsuitable for a live read-only assessment. For a future authorized capture, fence writers and automatic restarts, stop cleanly, and capture each **entire** cold generation into protected staging. Preserve owner, modes, configuration, environment, certificates and sidecars. Follow [SQLite WAL guidance](https://sqlite.org/wal.html). Keep any remaining WAL with its database. Never assemble generations from different times or discard sidecars manually.
3. Encrypt each bundle independently before leaving the trusted boundary. Keep recovery material separate from the data and test access without the source host. Record version and authenticated integrity evidence privately. Retrieve the exact sealed version on an isolated, empty host. Reject unsafe archives, links, special files and unexpected owners. Compare trees before opening any application. Keep a pristine copy and start only a disposable clone with isolated loopback, no upstream, external clients or integrations.
4. Prove login with test identities, channel ACLs, permitted history, TLS, reconnect and rollback on that clone. Verify independent ZNC recovery with public networks blocked. Record total elapsed time including shutdown, retrieval, verification and operator waits. Target zero lost **accepted** writes through a final fenced copy. A planned write outage remains possible. Set the maintenance budget from the rehearsal. No real RPO or RTO follows from synthetic files.
5. In a separate cutover window, freeze automatic clients and publishers, take a final sealed generation, and verify it again. Keep one authoritative writer. Test the replacement with restricted clients before reconnecting the two stations, then re-enable approved integrations individually. Prevent duplicate bot identities and replays. Confirm history boundaries, TLS, channel membership, a new independent backup and isolated readback. Observe through a restart and a backup cycle under their own approvals.
6. Before new accepted writes, fence the destination and return to the untouched source and old pins if any check fails. After accepted writes, freeze both sides and recover the latest authoritative generation first. Never resume the stale source automatically. Keep the source protected until restore, reconciliation and operator acceptance are documented.

### Offline checks

Run from repository root with Python 3.12+, PyYAML, Node, kubectl and GnuPG. Neither script requires cluster credentials.

```sh
python3 -IB experiments/bengal-rbxnet/test_offline.py -v
python3 -IB experiments/bengal-rbxnet/synthetic_drill.py
```

The drill creates only generated fixtures. Each component has separate encryption and recovery homes and an ephemeral in-memory passphrase. It cannot read an operator-supplied archive. It tests the file transfer procedure locally, without running a database, daemon or container. It supplies no evidence of actual key custody or off-site recovery.

On **trusted, read-only, offline** staging only, the comparator accepts a component and two absolute paths to the corresponding component directories. For example:

```sh
python3 -IB experiments/bengal-rbxnet/compare_copy.py ergo /offline/source/ergo /offline/restored/ergo
```

The comparator assumes the documented layout, compares every file, directory, numeric owner, group, mode and contents, and emits counts only. It rejects missing required files, divergent WAL copies, links and special files. Review any deviation before proceeding. It does not authenticate the source, secure untrusted extraction, compare ACLs or extended attributes, or validate application semantics. Verify those separately. Do not print member names or credentials in a public record.

## 3. Workbench retirement and future worker

Keep this track independent of the IRC cutover until both sign-offs. The infrastructure owner coordinates with the Maestro and FlightDeck owners. The [recovery plan](https://github.com/rbxrobotica/rbx-resilience/pull/16) and [admission change](https://github.com/rbxrobotica/rbx-infra/pull/450) cover a separate dependency.

1. Preserve repo clones, worktree-specific state, untracked and ignored inputs, unpublished commits, stashes, contracts, logs and mission delivery receipts under the appropriate retention policy. A Git bundle alone misses uncommitted work. Verify restoration without exposing content. Review tool, SSH, registry, CI and cluster access separately. Never copy personal tokens onto a worker.
2. Require current mission, dispatch and lease evidence from the authorized application owner, an isolated Maestro restore receipt, an alternative executor or accepted downtime, and proof no work can be claimed. Never call a claim endpoint to observe queue health. Poll errors, an empty marker or an unavailable backend do not prove quiescence.
3. After explicit approval, fence new work, disable all restart paths including the watchdog and user runner, and verify no executor, heartbeat, advancing poll, new claim or in-flight delivery for multiple intervals. Have the application owner reconfirm the queue. Preserve messaging and independent access during this stage. Keep legacy admission disabled before any service recovery that could wake the runner.
4. Review [scoped identities](../../docs/runbooks/AGENT-CLUSTER-ACCESS-AUDIT.md), owners and audit activity. Prepare dedicated GitOps and credential retirement changes. Verify loss of access without disclosing credentials. Keep guardrails until identities and grants are retired. Reconcile the inventory, workbench bootstrap, tunnels, mesh identity, monitoring and recovery dependencies. Rollback after revocation requires fresh approved identities.
5. Only after separate human acceptance of the IRC move, workbench recovery and access retirement, authorize a clean rebuild. Never join the existing host in place. The [role](../../bootstrap/ansible/roles/k3s-agent/tasks/main.yml) starts the agent before setting taints. A future review must supply [registration taints](https://docs.k3s.io/cli/agent) before first start, verify quarantine and [protected label enforcement](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/), and qualify the clean machine before any application placement.
