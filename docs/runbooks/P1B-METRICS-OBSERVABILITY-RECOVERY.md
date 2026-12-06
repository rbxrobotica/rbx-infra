# Runbook - P1-B Metrics and Observability Recovery

Status: active recovery notes and GitOps guardrails; operational actions remain human-gated.

This runbook covers the P1-B recovery path for cluster metrics and observability
ownership. It does not authorize a sync, patch, delete, restart, or Helm action
by itself.

## Scope

P1-B started with two live findings from the 2026-07-08 read-only review:

- `metrics-server` was installed by the k3s addon manager in `kube-system`, but
  the Deployment had `spec.replicas: 0`; the `metrics-server` Service had no
  endpoints, `v1beta1.metrics.k8s.io` was `MissingEndpoints`, and `kubectl top
  nodes` failed.
- `kube-prometheus-stack` was intended to live in `monitoring`, but an older
  untracked stack also existed in `default`. Its node-exporter pods were Pending
  because port `9100` was already owned by the intended `monitoring` stack.

As of 2026-07-10, both recovery gates are closed by read-only verification:

- `metrics-server` is `1/1` Ready, its Service has a ready endpoint,
  `v1beta1.metrics.k8s.io` is `Available=True`, and `kubectl top nodes` returns
  all four RBX nodes.
- `kube-prometheus-stack` is `Synced/Healthy` in `monitoring`; the duplicate
  `default` namespace resources and PVCs for `app.kubernetes.io/instance=kube-prometheus-stack`
  are absent.
- Prometheus, Grafana, Alertmanager, kube-state-metrics, node-exporter, and
  Promtail are running under the intended `monitoring` owner. Loki is running but
  remains a watch item because `loki-0` has a high historical restart count.
- Prometheus currently sees `CrashLoopBackOff` signals for `truthmetal` and
  `rbx-ledger`, which remain Workstream D application-health follow-ups.

## Repository change

`platform/monitoring/kube-prometheus-stack.yml` temporarily disables Prometheus
Operator admission webhooks and removes `Replace=true` from sync options:

```yaml
prometheusOperator:
  admissionWebhooks:
    enabled: false
```

Reason: after the first P1-B merge, ArgoCD no longer failed on repeated
`kube-webhook-certgen` hook RBAC creation, but it still failed because:

- `Replace=true` attempted to replace the bound Grafana PVC, which Kubernetes
  forbids because most PVC spec fields are immutable after binding.
- The existing `prometheusrulemutate` webhook had an invalid CA/certificate and
  rejected PrometheusRule reconciliation.

Disabling admission webhooks is a temporary unblock so the chart can reconcile.
Regenerating webhook certificates is a separate maintenance-window action.

`ServerSideApply=true` is enabled for this Application because the chart renders
large Prometheus Operator CRDs. Client-side apply stores previous desired state in
`kubectl.kubernetes.io/last-applied-configuration`; after the P1-B alert merge,
ArgoCD retried CRD patches that exceeded Kubernetes' annotation size limit.
Server-side apply keeps the CRDs in desired state without depending on that large
annotation.

Do not set `crds.enabled: false` as a routine workaround while automated prune is
enabled. The CRDs are already tracked by the Application; removing them from the
rendered desired state could make them prune candidates. If CRD ownership changes,
handle it as a dedicated maintenance-window migration with explicit backup and
rollback criteria.

## Initial alert coverage

`platform/monitoring/kube-prometheus-stack.yml` adds the first P1-B
`additionalPrometheusRulesMap` group for metrics that are already present in the
current Prometheus scrape set:

- `RBXMetricsServerEndpointMissing` fires when the `metrics-server` endpoint has
  no ready address.
- `RBXPodCrashLoopOrImagePull` fires when any pod container remains in
  `CrashLoopBackOff`, `ImagePullBackOff`, or `ErrImagePull`.
- `RBXCriticalEndpointNotReady` fires when a `langfuse`, `rbx-ledger`,
  `truthmetal` or `websites` endpoint set has no ready backend address.
  `websites` holds the public brand sites.

### Public brand sites (`websites`)

The rules for the brand sites read an explicit inventory in
`platform/monitoring/kube-prometheus-stack.yml`: one Endpoints name and one
Certificate name per site, added in the change that deploys the site. Today the
inventory has Initelo (`initelo`, `initelo-tls`).

- `RBXWebsiteEndpointMissing`: kube-state-metrics exports no Endpoints object
  for a registered site for 15 minutes.
- `RBXWebsiteCertificateNotReady`: a Certificate of the namespace is not Ready
  for 30 minutes.
- `RBXWebsiteCertificateExpiringSoon`: a Certificate of the namespace has less
  than 14 days left, or has expired, for 1 hour. A Certificate that was never
  issued is left to the alert above.
- `RBXWebsiteCertificateMetricsAbsent`: a registered Certificate has no
  readiness or no expiration series for 15 minutes.

The certificate series are intended to come from the cert-manager controller,
with `prometheus.enabled: true` in `platform/cert-manager/application.yml` and
the `kubernetes-pods-annotations` scrape job. That is configuration, not proof
of collection. After any change to it, verify in Prometheus that
`up{job="kubernetes-pods-annotations", kubernetes_namespace="cert-manager"}` is
1, that `certmanager_certificate_ready_status{namespace="websites"}` returns
each registered Certificate with the `namespace`, `name`, `condition` and
issuer labels, and that the four alerts are loaded without evaluation errors.

What the inventory is for: readiness and expiry are checked for every
Certificate of the namespace that cert-manager exports, and the no ready
backend rule for every Endpoints object that kube-state-metrics exports there.
Only the disappearance of an object, or of its series, needs a name to look
for, so only a registered name is covered by the two inventory alerts.

What these alerts do not cover: the disappearance of a Certificate or Service
that is not in the inventory; whether cert-manager's own view of the cluster is
current; the public path (DNS, ingress, the certificate actually served);
delivery of the notification; and whether anyone reads it. A probe of the
public address is still missing.

How the signal travels:

```text
Certificate and Endpoints objects (Kubernetes API)
        |                          |
cert-manager controller      kube-state-metrics
(port 9402, pod annotations) (kube_endpoint_*)
        |                          |
        +------> Prometheus <------+
                 (scrape, rules)
                       |
                 Alertmanager
                       |
               SMTP relay, mailbox
                       |
                 the operator
```

What happens when each dependency fails:

| Dependency | What fails | How it becomes visible | Degraded behaviour and recovery | Blind spot |
| --- | --- | --- | --- | --- |
| Kubernetes API server | cert-manager and kube-state-metrics stop seeing changes. The controller exits when it cannot renew its lease for 40 seconds, and is restarted | Nothing in these rules while the interruption is shorter than the windows below; after that, the two inventory alerts | The ingress keeps serving the sites. The rules keep the last sample of each series for 20 minutes. The controller comes back by itself | The exported state can be older than the cluster's. A short interruption leaves no alert |
| cert-manager controller, or its scrape on port 9402 | No certificate series | `RBXWebsiteCertificateMetricsAbsent` after 15 minutes, for a registered Certificate | Readiness and expiry keep the last sample for 20 minutes, then stop seeing the Certificate until samples return. Certificates already issued keep being served; issuance and renewal wait | A Certificate outside the inventory disappears silently |
| kube-state-metrics | No `kube_endpoint_*` series | `RBXWebsiteEndpointMissing` after 15 minutes, for a registered site. The alert cannot tell a missing object from a missing exporter | `RBXCriticalEndpointNotReady` cannot fire while the series are absent. It recovers with the exporter | A site outside the inventory |
| Prometheus (one replica, `local-path` volume) | No rule is evaluated | Nothing. `Watchdog` is routed to the `null` receiver and nothing outside the cluster watches it | After a restart Prometheus restores pending alerts when it was down for less than its outage tolerance (1 hour by default). Loss of the node or of the volume loses the history and restarts every clock | The failure of the monitoring stack itself is silent |
| Alertmanager (one replica, `local-path` volume) | Alerts fire and nobody is told | Nothing by e-mail | Prometheus keeps sending an alert while it fires, so the notification goes out when Alertmanager returns. Silences and the notification log are on the node-local volume | Same path as every other alert |
| SMTP relay and mailbox | The notification is not delivered, or is delivered and not read | Nothing: the failure of the channel cannot be reported through the channel | Alertmanager retries, and repeats a firing alert every 12 hours (4 hours for `critical`) | One receiver, one channel, no acknowledgement. Delivery was observed on 2026-11-28; that anyone reads the mailbox was not |

The options considered for collecting the certificate series:

| Option | What it needs | Trade-off |
| --- | --- | --- |
| Pod annotations read by the `kubernetes-pods-annotations` job (chosen) | One chart value. No new object | Works at sync wave -5, before the monitoring CRDs exist. In exchange every controller metric is ingested, there is no relabeling for this target alone, and the scrape depends on a generic job |
| The chart's ServiceMonitor or PodMonitor | The CRDs of kube-prometheus-stack present when cert-manager syncs, and a selector that matches | The usual way with the operator. Not taken: cert-manager and the monitoring stack are both at wave -5, so on a rebuilt cluster the CRD may not exist yet |
| A probe of the public address (blackbox exporter) | A new exporter and its rules | Sees what a visitor sees: DNS, ingress and the certificate actually served. Does not see why an issuance is pending. It complements these rules and is still missing |
| Certificate state from kube-state-metrics (custom resource state) | More kube-state-metrics configuration and RBAC | Reads the API object instead of cert-manager's own report. More configuration to keep than one chart value |

The endpoint rules read `kube_endpoint_*`, which kube-state-metrics builds from
the Endpoints API. Kubernetes deprecates that API from 1.33 and this cluster
already prints the deprecation warning. The Endpoints objects of `websites`
still exist (read on 2026-11-28). That kube-state-metrics exports them for this
namespace is a check of the release procedure below, not something verified
yet. The rules have to move to the EndpointSlice metrics, and that move must
not wait for the API to stop being served: the objects may stop being written
before that.

Operating notes:

- The readiness and expiry alerts identify a Certificate by namespace and name
  and take the worst of the latest samples of its series over the last 20
  minutes, so a controller restart does not restart their clock. More than 20
  minutes without samples does; for a registered Certificate
  `RBXWebsiteCertificateMetricsAbsent` fires no later than that evaluation.
  Firing is not delivery of the notification.
- Because the worst recent sample wins, a recovery first reported by a new
  controller pod takes up to 20 minutes to clear the alert, and can let a
  pending alert fire in that time.
- After changing a Certificate's `issuerRef`, restart the cert-manager
  controller: v1.14 keeps exporting the gauges of the previous issuer until
  then, which the 20 minute window does not bound, and the alerts take the
  worst value they see.
- A new site whose host names do not resolve to the ingress yet cannot complete
  HTTP-01, so `RBXWebsiteCertificateNotReady` fires for it 30 minutes after it
  is deployed. That alert is not waived by this explanation. A rollout that
  accepts it needs, in its own pull request, the name of the pending
  Certificate, the reason, and a dated DNS cutover that bounds it; an alert on
  any other Certificate, or one that outlives the cutover, is investigated with
  `docs/runbooks/CERT-MANAGER-DEBUG.md`.

Releasing a change to these rules or to the cert-manager metrics setting.
A check that fails leaves the release unaccepted until it is explained.
The result of each step is recorded in the pull request that makes the change.
This repository is public, so the pull request carries a summary and the raw
output stays in the operator's private evidence. A release without that record
is not accepted.

1. Before the merge, record the baseline:
   - the cert-manager pods and the Prometheus pod are Running and Ready. For
     each, record the restart count and the reason, exit code and time of the
     last termination (`lastState.terminated` in the pod status), so that a
     restart seen later can be told from a pattern that was already there. A
     termination by out-of-memory, or one without an explanation, is resolved
     first;
   - Prometheus memory against its 2Gi limit;
   - `kubectl get certificate -n websites` and
     `kubectl get endpoints -n websites` show every registered name, Ready and
     with addresses;
   - current evidence that the `email-ops` route delivers: a recent alert
     notification received, or a controlled test of the route.
   An unexplained failure there is resolved first.
2. After the sync, within 15 minutes:
   - the cert-manager controller pod is Running and Ready with the three
     `prometheus.io/*` annotations;
   - `up{job="kubernetes-pods-annotations", kubernetes_namespace="cert-manager"}`
     is 1;
   - for each registered Certificate,
     `certmanager_certificate_ready_status{namespace="websites"}` returns it
     with its `namespace`, `name`, `condition` and issuer labels, the
     `condition="True"` series at 1, and
     `certmanager_certificate_expiration_timestamp_seconds` is positive and
     matches the certificate's real expiry;
   - for each registered site, `kube_endpoint_info{namespace="websites"}` and
     `kube_endpoint_address{namespace="websites", ready="true"}` return its
     Endpoints object and backends;
   - the five rules this section depends on (`RBXCriticalEndpointNotReady`,
     `RBXWebsiteEndpointMissing` and the three `RBXWebsiteCertificate*`) are
     loaded without evaluation errors and inactive, apart from one explained
     in advance by the pull request.
3. Observe for 60 minutes:
   - the change replaces the cert-manager controller pod once: a new pod, whose
     restart count starts at 0. That replacement is expected. Any increase of a
     restart count after it, in Prometheus or in a cert-manager container
     (controller, cainjector, webhook), is a failed check;
   - such a restart is accepted only when its cause is established with
     evidence taken at the time (the log of the previous container, the events
     of the pod, the probe counters) and step 1 had already recorded that same
     cause. A clean exit code, or a resemblance to earlier restarts, is not a
     cause;
   - Prometheus memory is not climbing towards its limit;
   - none of those alerts is firing.
4. Roll back, by reverting the pull request, if the controller is not Ready 10
   minutes after the sync, if Prometheus restarts or exceeds 85% of its memory
   limit, or if `RBXWebsiteCertificateMetricsAbsent` fires and the scrape
   cannot be fixed within the hour. The revert removes this coverage again.

The following Workstream B alerts remain pending until their metric sources are
scraped or exposed: ArgoCD app health, cert-manager certificate readiness or
expiry outside the `websites` namespace, APIService condition status, and etcd
snapshot age or sync failure.

## P1-C Prometheus OOM recovery

After PR #94 merged on 2026-07-09, `root` and `platform` reconciled the merge
commit and `kube-prometheus-stack` became `Synced`. The remaining degraded state
moved to the Prometheus custom resource: pod
`prometheus-kube-prometheus-stack-prometheus-0` was `CrashLoopBackOff` because
the `prometheus` container was repeatedly `OOMKilled` while replaying WAL and
running TSDB compaction/checkpoint work.

Declarative remediation:

- Increase Prometheus memory request from `256Mi` to `512Mi`.
- Increase Prometheus memory limit from `512Mi` to `1536Mi`.
- Reduce `retentionSize` from `9GB` to `6GB` on the existing 10Gi PVC, leaving
  head, WAL, and compaction overhead outside the retention target.

Read-only exit criteria after ArgoCD reconciliation:

- `kube-prometheus-stack` is `Synced/Healthy`.
- `prometheus-kube-prometheus-stack-prometheus-0` is `2/2 Running`.
- The `prometheus` container has no new `OOMKilled` restart after the rollout.
- Prometheus service and Grafana service remain `Healthy` in ArgoCD.

Rollback posture:

- Revert the Git resource/retention change if the new limit creates node pressure
  or scheduling failures.
- Do not delete the Prometheus PVC or manually compact TSDB data outside an
  approved maintenance window.

## Metrics-server recovery gate

`metrics-server` is a k3s-managed addon, not an ArgoCD Application in
`rbx-infra`. Its 2026-07-10 recovery is verified; any future mutation to restore
or roll back it still requires a separate operator-approved action.

Read-only precheck:

```bash
kubectl get deploy metrics-server -n kube-system -o wide
kubectl get svc,endpoints metrics-server -n kube-system
kubectl get apiservice v1beta1.metrics.k8s.io -o yaml
kubectl top nodes
```

Human decision points:

- Confirm whether `replicas: 0` was intentional.
- Confirm whether k3s config disables or overrides the metrics-server addon.
- Choose the least-invasive approved action to restore one replica.
- Record the rollback action before changing the Deployment or k3s server config.

Exit criteria:

- `metrics-server` has one Ready pod.
- `endpoints/metrics-server` has at least one address for port `https`.
- `v1beta1.metrics.k8s.io` condition `Available=True`.
- `kubectl top nodes` returns all four RBX nodes.

## Observability consolidation gate

Read-only precheck:

```bash
kubectl get applications.argoproj.io -n argocd kube-prometheus-stack -o yaml
kubectl get all -n monitoring -l app.kubernetes.io/instance=kube-prometheus-stack
kubectl get all -n default -l app.kubernetes.io/instance=kube-prometheus-stack
kubectl get pvc -n default -l app.kubernetes.io/instance=kube-prometheus-stack
```

As of 2026-07-10, no matching resources or PVCs were found in `default`; the
intended Grafana PVC exists in `monitoring`.

Human-gated cleanup sequence if the duplicate `default` stack reappears:

1. Verify the `monitoring` stack is healthy enough to be the owner.
2. Save a resource inventory for the untracked `default` stack.
3. Delete only resources labeled `app.kubernetes.io/instance=kube-prometheus-stack`
   in `default`, after confirming no PVC/data retention requirement exists.
4. Reconcile `kube-prometheus-stack` in ArgoCD only after the hook conflict and
   orphaned `default` resources are understood.
5. Verify `monitoring` node-exporters remain Ready on all nodes and no duplicate
   port `9100` scheduler conflict remains.

## Rollback posture

- If disabling admission webhooks blocks a future chart upgrade, revert the Git
  change only after the webhook certificate/CA bundle has been regenerated and
  verified.
- If removing `Replace=true` leaves an intended immutable-resource change
  unapplied, handle that resource explicitly in a dedicated maintenance window;
  do not re-enable broad replace for the whole Application by default.
- If `metrics-server` restore causes instability, roll back only the approved
  operational action taken for metrics-server; do not change ArgoCD apps as part
  of that rollback unless separately authorized.
- If cleanup of the `default` stack removes an unexpected dependency, stop and
  restore from the saved inventory or cluster backup path selected by the
  operator.

## Do not do without explicit authorization

- `kubectl scale`, `kubectl patch`, `kubectl delete`, or `kubectl rollout`.
- `argocd app sync`, `argocd app rollback`, or `argocd app set`.
- `helm upgrade`, `helm uninstall`, or direct release mutation.
- Node service restarts or k3s config edits.
