# Catalog console placement trial

**Status: proposed, held for review.** The [catalog Application](../../gitops/app-of-apps/rbx-catalog.yml) follows main with automated synchronization, pruning and self-healing. A merge can start production deployment. Require a separate approved maintenance window. No concurrent placement pilot, Robson rollout, manual sync, taint change or database operation belongs to this trial.

## Hypothesis and scope

Moving one stateless UI off tiger should release its requests and could reduce CPU wait. Measure the effect on etcd separately. The [console](../../apps/prod/rbx-catalog/console-deploy.yml) uses no persistent volume or application secret. Its frontend source at 259b446 has no identified in-cluster API dependency. Disable the default service account token mount and retain the existing registry pull reference. The [catalog API](../../apps/prod/rbx-catalog/api-deploy.yml) stays in place. Its 24-hour ingress count was roughly 51k successful 200 responses versus 122 for the console. HTTP counts alone cannot establish business criticality.

Follow [ADR-0010](../adr/ADR-0010-bengal-ubuntu-2604-pilot.md). Allow only the existing pilot taint, keep analytics excluded and restrict candidates to bengal and tiger. Weight 100 favors bengal. Other scoring rules can still select tiger. A replacement on tiger counts as zero relief. The pilot has one replica and provides no additional steady-state redundancy.

## Read-only baseline

UTC on 2026-12-25 (evening of December 24 in Brasília). At 00:41–00:44 the catalog was Synced/Healthy with both Deployments 1/1 on tiger, one ready endpoint each, no claims or HPA, Cluster service routing. Both console HTTPS origins returned 200. Bengal reported Ready in 2,879 recorded observations over 24 hours. Verify worker security, registry pulls and service routing separately. The console had five restarts since creation, about two over 24 hours. Its last exit was Completed (0). Verify a quiet baseline and check for OOM or probe failures before proceeding.

| Scheduling budget by requests | CPU | Memory |
| --- | ---: | ---: |
| Current tiger headroom | 240m | 1,005 MiB |
| Current bengal headroom | 3,970m | 7,840 MiB |
| Projected tiger once the old console pod exits | 340m | 1,133 MiB |
| Projected bengal with the replacement | 3,870m | 7,712 MiB |

The console requested 100m/128Mi and consumed about 58m CPU over ten minutes. The 350m/576Mi combined budget in [#437](https://github.com/rbxrobotica/rbx-infra/pull/437) still lacks 10m on tiger even if this trial succeeds. Recheck actual placement and headroom. A separate daemon placement assessment must account for Recreate and the current replica on sumatrae. This change grants no release clearance.

### Control plane evidence

Seven local etcd metrics requests per voter, 40 seconds apart, around 00:43:15–00:47:23. One intermediate tiger request timed out. First and last samples succeeded. Values below use cumulative histogram differences. The p99 range is the bucket containing the 99th percentile, with an exclusive lower edge. CPU pressure uses the 240-second delta of Linux CPU PSI some, around 00:42:32–00:46:34.

| Voter | CPU wait | WAL fsync >128 ms / total | WAL p99 (ms) | Backend commit p99 (ms) | Slow applies | Failed proposals |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| tiger | 95.22% | 190/819 | 512–1,024 | 1,024–2,048 | 671 | 10 |
| altaica | 43.21% | 3/1,346 | 16–32 | 32–64 | 64 | 0 |
| sumatrae | 16.41% | 2/1,350 | 32–64 | 32–64 | 14 | 0 |

All three still saw a leader with no observed leader changes. Tiger also had the highest mean guest disk write completion time (12.05 ms versus 1.62 and 1.92 ms). Guest disk timing averages many operations. WAL sync measures elapsed time and includes scheduling delay. Network round trips also showed outliers. These samples isolate the worst stalls to tiger but cannot attribute them exclusively to storage, CPU, networking or any workload. See the [etcd performance FAQ](https://etcd.io/docs/v3.6/faq/).

## Procedure and stop conditions

1. Before review, run `kubectl kustomize apps/prod/rbx-catalog` offline and compare to the reviewed base. Only the console placement, token mount, update strategy and minimum ready time may differ. Verify unchanged images, requests, probes, Service selectors, API and Argo policy.
2. Before any separately approved deployment, confirm fresh worker review, exact hostname and taint, compatible architecture, schedulable surge on bengal and a 100m/128Mi rollback slot on tiger. Check the render and application revisions again. Require a healthy control plane including fresh, continuous 15-minute coverage, no API 5xx, etcd errors or leader change. Hold on any ambiguity or concurrent rollout.
3. During an approved trial, watch both ReplicaSets, endpoints and HTTP status on both console hosts. The replacement must remain Ready for 30 seconds before the controller can retire a healthy old replica. Service routing can start as soon as the new pod is Ready. Check the page and catalog reads through the UI, image identity, probe results and token mount. Stop progression on wrong placement, Pending, pull errors, restarts, unavailable endpoints, functional or control-plane regression.
4. After convergence, require exactly one Ready console pod on bengal, unchanged API on its original node, no old console pod on tiger and the expected request release. Repeat direct API and native etcd checks, scrape coverage, error counters, CPU and I/O pressure and WAL/backend histograms for 15 minutes. Compare equal intervals. If slow writes persist, investigate host storage latency and scheduling independently. Keep Robson on hold until its own checks and approvals pass.
5. For rollback, freeze further promotions and verify spare capacity outside the pilot. With explicit approval revert the placement commit through GitOps. Verify the old render, one Ready console outside bengal, API health and both HTTPS routes. The old scheduling rules do not guarantee tiger. If the replacement never became healthy, preserve the old healthy pod. Never force-delete pods to make room.
