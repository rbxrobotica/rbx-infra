# Maestro availability and shared admission custody

Owner: the FlightDeck integration coordinator. Outreach Swiss owns its plan,
sources and dry-run acceptance. Infrastructure resilience owns RBXNet migration,
Corbetti worker onboarding, sandbox runtime and cluster capacity. The operator
retired the Corbetti agent laboratory on 2026-12-03; do not start its daemon or
apply its old workbench role as an incidental recovery step.

## Observed fault and scope

Read-only observations on 2026-12-03 found:

- FlightDeck has two ready replicas; Maestro has no ready endpoint and its pod
  reports `CreateContainerConfigError` for `maestro-flightdeck-key`.
- Maestro's Kubernetes SecretStore is `Ready=True`, points at `rbx-ia-br`, and
  ESO reports that the named source Secret is absent. The source and target
  lookups returned NotFound, not a successful lookup with a missing property.
- Canonical custody `pass rbx/maestro/flightdeck-key` is absent. No value was
  generated or rotated during diagnosis.
- FlightDeck's core ExternalSecret deliberately omits optional bridge fields;
  its optional `MAESTRO_ADMIT_KEY` reference therefore has no projected value.

This change makes the optional admission reference non-blocking for Maestro
startup. The existing middleware still returns HTTP 503 on admission without
its key. It also omits `AGENT_LOOP_RUNNER_KEY`, leaving the retired global
workbench surface at HTTP 503 without deleting or rotating its custody.
It does not provision dispatch, turn ACT into execution, activate V1,
or authorize V2 production execution. Separate keys, repository allowlisting,
request fingerprint, approval and fencing remain mandatory.

The resilience audit found the legacy Corbetti runner still active/enabled and
polling (238 requests in its two-hour sample). Its queue inventory found no
active/eligible lease or FlightDeck activation. Revalidate that inventory at
the operation cutoff; a past empty queue is not ongoing authorization.
It also found a 132,180-byte `rbx_maestro.dump` dated 2026-12-03 in external
Contabo object storage, but no established isolated restore, independent-provider
copy or RPO/RTO. WAL archiving and pgBackRest were absent. This evidence does
not yet satisfy the production recovery gate below.

The two consumers project one dedicated admission-only source:

```text
pass rbx/maestro/flightdeck-key
  -> rbx-ia-br/maestro-flightdeck-key [key]
     -> rbx-maestro/maestro-flightdeck-key [key]
        -> AGENT_LOOP_FLIGHTDECK_KEY
     -> rbx-flightdeck/maestro-flightdeck-key [key]
        -> MAESTRO_ADMIT_KEY
```

FlightDeck receives a nominal `get` grant on that one Secret. No list/watch,
core application fields, unrelated credentials or dispatch key are added.
The core FlightDeck ExternalSecret is unchanged, so an unconfigured optional
bridge cannot prevent reconciliation of its database and identity settings.

## Production gates

These are required before a merge that auto-syncs, custody creation, Ansible
apply, ArgoCD sync or restart. This PR is a proposal, not that authorization.

1. Obtain current operation-specific operator authorization and a complete
   `rbx-state-backup-iac-recovery` preflight. Record the Maestro database backup,
   isolated restore, RPO/RTO and credential recovery evidence. Maestro's database
   recovery was **not established by this incident diagnosis**. A FlightDeck
   backup does not establish Maestro recovery.
2. Have infrastructure confirm that the retired workbench cannot resume polling
   when Maestro becomes available. Audit pending missions/leases. The reviewed
   Deployment removes its global runner env reference, but source creation
   must wait until that rollout is complete. Have the infrastructure owner
   prepare stopping/disabling the retired daemon with the operator; do not
   stop infrastructure-owned workloads or revoke their keys as a side effect.
3. Put both ArgoCD applications into a controlled idle hold before merging this
   change. Preserve prune policy and databases/PVCs; reconcile only the reviewed
   source RBAC, projections and web Deployments. Do not apply the full overlay
   or infrastructure fleet to recover a single optional credential.
4. Establish custody through the approved pass flow: at least 32 random bytes,
   encoded base64url without padding, in the exact canonical entry, with private
   encrypted remote custody and owner recovery. Never print the generated value,
   pass it as a command argument or store it in Git. The helper intentionally
   does **not** generate a missing entry or rotate an existing value.

## Controlled sequence after gates are satisfied

1. Run the narrow Ansible playbook in check mode. It reads metadata and reports
   whether canonical encrypted custody and the named source exist. No pass value
   is decrypted and no resource is changed in this mode.
2. With the applications held and idle, observe their Git source revision and
   reconcile the nominal source Role/RoleBinding in `rbx-ia-br` first, then the
   dedicated ExternalSecret and web Deployment changes. Both consumer rollouts
   must be complete with the new optional admission references and the global
   runner key absent. Maestro can serve health while admission remains 503.
   **Do not create the source while an old required-key Pod waits on ESO:**
   it could start immediately with the retired runner still enabled.
3. Observe the completed rollouts' exact full Git SHA and pass it as
   `maestro_admission_git_revision`. The helper checks cluster identity,
   idle holds, the observed revision, completed rollouts and the exact optional
   references. It rejects dispatch, legacy runner declarations, or opaque
   `envFrom` in every container class. With separate approval, apply only
   `bootstrap/ansible/maestro-admission-credentials.yml`. It reads the existing
   canonical value into process memory and exclusively creates the source if
   absent. An existing different value, unexpected fields, ambiguous creation
   without matching readback or a concurrent conflict stops the operation.
   Nothing is patched, overwritten or deleted. Logs suppress upstream output.
4. Verify both dedicated ExternalSecrets Ready. Do not project the key through
   the core application Secret and do not add a dispatch credential. Secret sync
   does not reload the already-running consumers' environment. Plan an explicitly
   approved ArgoCD restart action or a reviewed PodTemplate revision to load the
   key, then verify health and the
   admission-only authentication surface. Do not assume Ready proves the key
   was loaded. Never log a key or create production test missions to prove this.
5. Record the source/target key agreement as a boolean computed in memory,
   healthy Pods/endpoints, middleware behavior, reviewed Git revision, rollback
   and retained evidence. Resume only the intended sync policy after approval.

Check-mode invocation (the kubeconfig is a private temporary owner file):

```sh
ansible-playbook bootstrap/ansible/maestro-admission-credentials.yml --check \
  -e kubeconfig_path=/private/operations/kubeconfig
```

Apply is the same scoped playbook **without** `--check`, with the observed full
`maestro_admission_git_revision` explicitly supplied after the gates above. It
must not be substituted with the fleet-wide secrets role or manual Secret edits.

## Pilot and neighboring PRs

- `rbx-flightdeck#27` / `rbx-infra#448`: Outreach Swiss owns the public-signal
  collector and its suspended CronJob. Preserve their worktrees. The infra PR
  also changes `rbx-flightdeck/deploy.yml` and `kustomization.yml`; rebase and
  check the combined render instead of overwriting either file.
- `rbx-infra#202`: older interactive-ingress credential proposal, not the shared
  FlightDeck admission credential. Its deployment/RBAC hunks must retain this
  optional-admission fix if integrated later. Do not repurpose its credential.
- `rbx-flightdeck#17` / `rbx-maestro#26`: open contract/documentation alignment;
  do not silently amend the standing-authorization or production gates.
- Weekly focus reserves FlightDeck migration `009`; Swiss collection owns `008`.
  Focus edits are planning only and create no execution or capacity movement.
- [FlightDeck #28](https://github.com/rbxrobotica/rbx-flightdeck/pull/28):
  private daily-focus board, kept separate from shared bridge changes.
- [Maestro #28](https://github.com/rbxrobotica/rbx-maestro/pull/28):
  reproducible local HTTP/PostgreSQL contract proof and the Job proposal;
  not Kubernetes scheduling or real FlightDeck receipt acceptance.

The first execution candidate is one Job per activated synthetic mission in an
isolated non-production sandbox. The Job needs a verified immutable image,
worker qualification, quota/deadline, repo-scoped short-lived access and durable
artifact/status evidence. The existing global runner key and `/leases/next`
queue must not be exposed to an untrusted Job. Existing TokenReview lifecycle
tokens do not authenticate the separate runner-key surface. Resolve a
mission-bound claim/credential or an actually isolated staging instance first.
No production environment may be relabeled as staging to bypass this gate.

A local synthetic contract proof, proposed Job limits or Swiss source dry-run
does not prove a Kubernetes Job ran or FlightDeck recorded its completion.
Acceptance must correlate the request/fingerprint, activation, Mission, fenced
lease, Job/pod UID, artifact URI/hash and returned FlightDeck status, including
timeout, missing-artifact, stale-holder and replay behavior. Keep public outreach
disabled for Swiss acceptance. Infrastructure qualification and live credentials
remain explicit dependencies, not hidden fallbacks to Corbetti.
