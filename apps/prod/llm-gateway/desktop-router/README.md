# Desktop bridges Mint and Cauê (GitOps-owned)

This overlay owns the Desktop bridge Deployments, Services, PDB/NetworkPolicies
and content-hashed ConfigMaps for `mint-deepseek` (Mint) and `thalamus-caue`
(Cauê). It deliberately does **not** own:

- `Secret/mint-desktop`, `Secret/thalamus-caue-tailscale`, `Secret/thalamus-caue-ts-state`;
- the two `local-path` RWO PVCs `mint-deepseek-route-affinity` and
  `thalamus-caue-route-affinity` (bound to `tiger`; moving them to another node
  is the P2/shared-coordination work in ADR-0503);
- the Thalamus policy pods (`mint-policy` / `caue-policy`), which are owned by
  the `thalamus` overlay in `apps/prod/thalamus/desktop-policy.yml` (probes
  5 s, startupProbe and policy ConfigMaps content-hashed) and must be synced
  with that Application; see the 2027-01-01 policy 503 incident runbook.

## Source of truth and regeneration

`mint-gateway.py` and `caue-gateway.py` are generated single-file bridges; they
must remain byte-identical to `infra/llm-gateway/desktop-router/render.py`
output. `test_gitops_render_sync.py` enforces this in CI. Regenerate with:

```bash
python3 -B infra/llm-gateway/desktop-router/render.py mint apps/prod/llm-gateway/desktop-router/mint-gateway.py
python3 -B infra/llm-gateway/desktop-router/render.py caue apps/prod/llm-gateway/desktop-router/caue-gateway.py
```

`caue-serve.json` is the Tailscale `serve.json` mounted at `/etc/ts-serve`;
keep it in sync with the gateway's loopback port (`127.0.0.1:8080`).

Startup/readiness probes use native `tcpSocket` (`desktop` for Mint, `callback`
for Cauê), not exec-Python. On a CPU-starved node (`tiger` P0, 2027-01-01),
spawning Python in probes timed out, accumulated CPU load and caused restart
loops; keep `/readyz` for authenticated/manual checks and avoid exec probes.

## Rollout and rollback

**Prerequisites:** apply only after the target bridge code version has passed
`preflight` and a synthetic check in a non-production namespace; back up the
live Deployment, code ConfigMap, policy ConfigMap and `routes.pre-rollout.sqlite`
inside the PVC (see `rollout_check.py preflight <profile>` backup commands).
Preserve `maxUnavailable: 0` for Mint; Cauê is `Recreate`, so schedule it in a
quiet window and verify `/readyz` manually.

1. Sync the `llm-gateway` Application (manual sync, no prune) or render with
   `kubectl kustomize apps/prod/llm-gateway`. The ConfigMap generator's hash
   suffix changes the Deployment volume reference, which triggers the rollout.
2. Mint first: wait for 2/2 Ready, then run
   `python3 -B infra/llm-gateway/desktop-router/rollout_check.py preflight mint --expect-rendered`
   and `audit mint` on the live logs.
3. Cauê second: verify the new pod is 2/2 Ready and `GET 127.0.0.1:8080/readyz`
   inside the gateway container returns `ready: true`; run `preflight caue --expect-rendered`.
4. **Rollback:** revert the manifest/script commit in Git and sync the previous
   revision (or restore the backed-up Deployment/ConfigMap YAML if the previous
   versions were not yet in Git). Restore `routes.pre-rollout.sqlite` from the
   PVC only if the older bridge must preserve pre-rollout affinity; otherwise
   old sessions may require new threads. Never restore a SQLite backup over a
   live pod while another bridge replica is writing to it.
