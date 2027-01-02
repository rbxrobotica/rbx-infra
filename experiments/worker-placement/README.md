# Public site placement previews

**Offline design only.** No Application targets these directories. Never apply their full render or use them as an Argo source. Each preview imports a whole production overlay for comparison, including unrelated resources. Promote one reviewed patch at a time in a separate future PR after the checks below. The existing Applications track main automatically.

## Sequence and expected benefits

1. Evaluate the [catalog console pilot](https://github.com/rbxrobotica/rbx-infra/pull/486) on Bengal independently, after worker checks. The API stays put. Preference allows fallback to Tiger, which frees nothing there. Require a fresh baseline after any change.
2. Qualify Corbetti separately as an agent. Do not join a workbench in place. Keep this step outside application release windows.
3. Consider the two replicas of **merovelis-site** first, then **initelo** in a separate window once any restarts are explained. Exclude the institutional backend, stateful workloads, analytics, databases, ingress, control plane components and Robson. The two site moves free little measured CPU. Use them to spread replicas and free scheduling requests only if the operational cost is justified.

With one replica of each site currently on Tiger and one on Altaica, the two moves together would release **70m / 88 MiB on each source** and require the same on each destination. Account separately for DaemonSets, system reserves, limits, peak usage and at least one surge slot per rolling Deployment. For serial site changes, budget at least another 50m / 64 MiB on each worker plus terminating pods. The catalog pilot needs a further 100m / 128 MiB on Bengal if successful. These are requests. Only measured CPU pressure, API errors and etcd latency can demonstrate relief.

## Prerequisites before a live proposal

- Review [the Bengal pilot](../../docs/adr/ADR-0010-bengal-ubuntu-2604-pilot.md), maintenance status, boot and network readiness, host identity and fleet controls. Keep the pilot taint. No general-purpose toleration.
- Before repurposing Corbetti, inventory remaining services and dependencies. Obtain owner approval for each cutover, a tested restore and rollback for messaging, and proof that legacy work has drained and cannot restart. Verify recovery of required data and retire old access under separate authorization. Require a clean rebuild, trusted host identity and hardening.
- [The agent role](../../bootstrap/ansible/roles/k3s-agent/tasks/main.yml) starts the agent before applying taints. Do not run it unchanged for this pilot. In a separate reviewed change, ensure [the proposed fragment](corbetti-agent.yaml.example) is present **before first registration**, with credentials handled separately. Check actual NoSchedule taints, any matching DaemonSets and workloads with broad tolerations. A taint alone does not isolate a node.
- On both workers require Ready, schedulable, no pressure, verified clock, CNI, DNS, service routing, registry pull by digest, runtime, network isolation and a successful disposable HTTP canary without app credentials or storage. Check the API and scheduler support revision-aware anti-affinity. Confirm Node authorizer and NodeRestriction enforcement before a trusted administrator approves the protected label. Never let an agent self-approve.
- Before each rollout, require **both** approved workers, capacity for rollback and surge, the exact image digest, healthy old replicas and endpoints, verified probes, a quiet restart baseline, no concurrent rollout and 15 continuous minutes of fresh API and etcd data on every voter without 5xx, errors, leader change or coverage gaps. Review disruption protection separately before worker maintenance. No release clearance follows from these previews.

## Failure behavior and recovery

A required rule restricts each site to the approved worker pair. Hard hostname anti-affinity applies to the same revision. A later revision can surge beside the previous one. If one worker is unavailable a replacement cannot restore both replicas on the survivor. One new pod can still become Ready and serve traffic, so block the rollout before it starts if either worker is missing. Removing an approval label does not evict running pods.

Roll one site at a time with zero planned unavailability and a 30-second minimum ready time. Check endpoint count, TLS, expected redirects, representative page content, digests, and actual placement. Hold subsequent work on a failed probe, restart, missing endpoint, scheduling or pull failure, unexpected traffic, or control plane regression. Repeat the 15-minute comparisons after convergence. Retain the last known good revision and reserve verified fallback capacity. If separately authorized, revert only the promoted patch through GitOps and verify both replicas and public responses again. Reverting restores the old policy, without guaranteeing the old hostnames.

## Local verification

From the repository root run `python3 -B -m unittest discover -s scripts/tests -p 'test_worker_placement.py' -v` with PyYAML and kubectl installed. The suite uses local Kustomize builds, compares every resource and checks the modeled eligibility constraints. It cannot prove admission, application behavior or actual scheduling.

References include [Kubernetes scheduling constraints](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/) and [K3s agent registration](https://docs.k3s.io/cli/agent).
