# Verifying a K3s voter after a provider host move

On 2026-12-25 Contabo reported starting a live migration of Tiger following a
performance investigation. For this move the provider expected the VPS address
and passwords to remain unchanged and the physical host number and VNC endpoint
to change. The notice confirmed initiation only. Completion, console access and
cluster health each need separate evidence.

This procedure is read-only. Keep deployments on hold during a move. Do not run
`site.yml`, reinitialize K3s, rejoin voters, restore snapshots or change DNS,
SSH pins, kubeconfig or firewall rules as part of this check.

## 1. Identify the guest and recover the console route

1. Record start and completion times in UTC from authenticated provider notices.
   Match the VPS to the protected inventory. In the authenticated customer panel,
   check the guest address and compare **Host System** to the pre-move record.
   `Running`, uninterrupted uptime and a working SSH session do not prove completion.
   Missing confirmation or conflicting identities mean **hold**.
2. Resolve VNC again from the panel for that VPS (Contabo: **Servers & Hosting →
   VPS → More → VNC Control**). Treat saved console endpoints as stale after a
   move. Keep host numbers, addresses, ports, tickets and access details private.
   For future kits, include how to find the current console and recover account
   access and MFA offline. Refresh any private endpoint reference under a separate
   approved kit revision. Preserve the sealed original.
3. Check the guest identity against independently verified host fingerprints and
   the previous node UID, then use SSH with strict host key checking. If a pin or
   guest address differs, stop and reconcile out of band. Never accept a replacement
   pin based on a migration notice alone. Record console access as **untested**
   unless the guest has actually been identified through the console.
4. Check the age and independent availability of the latest verified etcd snapshot
   and recovery material. Escalate a gap before considering any invasive recovery.

## 2. Check bootstrap declarations offline

From the repository root, use Python 3 with PyYAML and a trusted pre-move operator
profile. Verify the profile against its independently held manifest first. Set
`RBX_PROFILE` to that private directory. Do not regenerate the reference from Git.

```sh
python3 -IB bootstrap/scripts/check_k3s_relocation.py --voters "${RBX_PROFILE:?}/voters.json"
```

The reference is a JSON object mapping `tiger`, `altaica` and `sumatrae` to
three distinct guest IPv4 addresses. The check compares `ansible_host` and
`k3s_cluster_init` in `bootstrap/ansible/inventory/hosts.yml` and `k3s_init_host`
and `k3s_server_ip` in `bootstrap/ansible/group_vars/all/main.yml`. Tiger is the
bootstrap seed, independent of the elected etcd leader. Its guest IP is used for
join and TLS configuration. A VNC address never belongs in those fields.

Require exit 0 and `static_inventory: match`. This only checks those files, not
Ansible overrides, live endpoints or trust. On failure, investigate the mismatch
before any further action. No inventory edit is expected for a host-only move.

## 3. Start a fresh window after completion

Use the verified operator copy of the [three-voter observer](https://github.com/rbxrobotica/rbx-resilience/pull/17)
with the approved SSH aliases, a temporary local SSH agent and guest addresses
from the authenticated inventory. Keep results in a private directory outside Git.

```sh
python3 -IB "${RBX_PROFILE:?}/observe-k3s-control-plane.py" \
  --peer "tiger=${RBX_TIGER_ADDRESS:?}" --peer "altaica=${RBX_ALTAICA_ADDRESS:?}" \
  --peer "sumatrae=${RBX_SUMATRAE_ADDRESS:?}" \
  --observer rbx-k3s-tiger --observer rbx-k3s-altaica --observer rbx-k3s-sumatrae
```

- Require 16 complete rounds a minute apart over 15 minutes. Every API readiness,
  etcd status and linearizable read must pass. Verify the same leader and term
  across rounds, member identities and no unexpected restarts. A point sample
  (`--once`) cannot qualify a rollout.
- Require continuous API telemetry on each voter (at least 29 samples, zero failed
  scrapes, gaps at most 45 seconds), available error counters, no resets and no
  API 5xx or etcd request errors. Restart the window after any gap or failure.
- Compare equivalent intervals before and after: CPU pressure (PSI `some`), K3s CPU,
  WAL fsync p99 bucket and fraction above 128 ms, slow applies and API latency.
  Flag missing data and review persistent saturation even if probes pass.
- Save UTC bounds and separate provider, console, inventory and health verdicts.
  Before a rollout, recheck Argo comparison, manual sync policy, current operations,
  node pressure and scheduling capacity for both hook and daemon. Repeat the window
  immediately before the change. Passing this procedure authorizes no operations.
