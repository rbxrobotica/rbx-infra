# Thalamus coordination API — staging overlay (Phase 1, ADR-0506)

**Not wired into ArgoCD or production.** Production Mint/Cauê stay on the
hardened SQLite ledger until the acceptance gates in
`docs/runbooks/THALAMUS-COORDINATION-STAGING-GATES.md` and
`docs/runbooks/THALAMUS-POSTGRES-MIGRATION-PLAN.md` are met and the operator
explicitly authorizes deployment/cutover.

## What this overlay prepares

- dedicated single-node staging PostgreSQL (`thalamus-coordination-pg`, 2 GiB
  local-path) — staging only; HA/DCS/PgBouncer/PgBackRest/PITR are production
  prerequisites owned by Infra-resiliência;
- 2 replicas of the authenticated coordination API (`maxUnavailable: 0`, PDB
  `minAvailable: 1`) using PostgreSQL blob backend so replicas share state
  without an RWO filesystem dependency; filesystem and object-store backends
  remain validated by the local suite/design docs;
- ClusterIP Service, ServiceMonitor (`/metrics`, 15s) and staging alert rules
  (API down/not ready, 5xx latency/availability, expired replay backlog, blob
  store near cap);
- no ingress, no gateway wiring, no production data migration.

## Prerequisites (out-of-band, never committed)

Create the staging namespace secrets (the staging namespace already exists in
the cluster):

```bash
kubectl -n staging create secret generic thalamus-coordination-pg \
  --from-literal=POSTGRES_PASSWORD='<random>'
kubectl -n staging create secret generic thalamus-coordination-db \
  --from-literal=database-url='postgresql://thalamus:<random>@thalamus-coordination-pg:5432/thalamus'
kubectl -n staging create secret generic thalamus-coordination-api \
  --from-literal=token="$(openssl rand -hex 32)"
```

Also required before applying:

1. Review/approval of Phase 1 artifacts and the coordination/HA requirements
   with Infra-resiliência (`rbx-resilience`).
2. Build and push the coordination API image from
   `infra/llm-gateway/coordination-api/Dockerfile` to
   `ghcr.io/rbxrobotica/thalamus-coordination-api:staging` (or pin an immutable
   digest by editing `kustomization.yml`), after vulnerability/secret review.
3. Confirm staging capacity/memory and that no production ArgoCD application
   references this overlay.

## Apply (manual, staging only)

```bash
kubectl kustomize apps/staging/thalamus-coordination-api >/tmp/thalamus-coordination-staging.yml
kubectl apply -f /tmp/thalamus-coordination-staging.yml
kubectl -n staging rollout status deploy/thalamus-coordination-api --timeout=180s
kubectl -n staging get pods,svc,pdb
```

Port-forward locally and run the synthetic gate smoke (no paid inference):

```bash
kubectl -n staging port-forward svc/thalamus-coordination-api 18080:8080 &
TOKEN="$(kubectl -n staging get secret thalamus-coordination-api -o jsonpath='{.data.token}' | base64 -d)"
python3 -B scripts/thalamus-coordination-smoke.py \
  --base-url http://127.0.0.1:18080 --token "$TOKEN"
```

Run the failure drills and record evidence as described in
`docs/runbooks/THALAMUS-COORDINATION-STAGING-GATES.md`. Staging does not
authorize production migration or cutover.
