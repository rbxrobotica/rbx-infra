# Robson December release and migration-hook placement

This record updates the release identity and admission gates for the placement proposal in [#437](https://github.com/rbxrobotica/rbx-infra/pull/437). The [November qualification](2026-11-29-robson-hook-tiger-qualification.md) describes measurements taken for the previous candidate.

## Exact release and render

Base `313469410b61b93d2e81572160ed0e5ed76b95ae` includes promotions `0953872` for the UI and `3134694` for the daemon. Both images come from Robson commit `a9ae347c668932b8bcc25064e1bf9d8e4d3245cb`.

| Image consumers | Rendered image | Published manifest digest | Verification |
| --- | --- | --- | --- |
| Migration hook, daemon | `ghcr.io/rbxrobotica/robson-v2:sha-a9ae347c` | `sha256:a6b750381e85fe9247ff592028be9e0c6ee4af35f7d5073a22cac8b50ebaefb0` | [Manifest push for this tag](https://github.com/ldamasio/robson/actions/runs/48796437176/job/150070685345). The direct GHCR request for this private image returned HTTP 403 with the available credentials. |
| Frontend | `ghcr.io/ldamasio/robson-frontend-v2:sha-a9ae347` | `sha256:c5298f6bac180c969897358154ece0b5a7c59dfd79ec9c302f5cec4afa591413` | GHCR response header and SHA-256 of the manifest body agreed. |

Offline Kustomize comparison covered all 18 rendered resources. The only difference was `spec.template.spec.nodeSelector.kubernetes.io/hostname` on `Job/robson/robsond-db-migrate`, from `altaica` to `tiger`. The images, sync wave, hook lifecycle, commands, SQLx safeguards and resource settings matched the new base. The daemon retains one replica and the `Recreate` strategy. The hook selector does not pin the daemon.

The `migrations` and `robson-store/migrations` tree IDs are identical between deployed source `ae18e2417430909a17fb2ca02cf47a6e3fa1e747` and December source `a9ae347c668932b8bcc25064e1bf9d8e4d3245cb`. A full sync still runs the hook's `db migrate` and `db init`. No SQL or hook execution was performed for this update. [Argo CD hook behavior](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-waves/)

## Production admission

The live read on December 11 at 18:20 UTC found 515m CPU and 1,813 MiB memory available by scheduler requests on tiger, with 51 available Pod slots. The 350m/576 MiB combined budget leaves 165m CPU and 1,237 MiB. Tiger was Ready and schedulable, with no hard taints or pressure conditions. These figures are a point-in-time snapshot and do not establish that the control plane can sustain a rollout.

Argo had compared `3134694` at 18:17 UTC, reported no active operation or current comparison error and retained the failed operation from December 1. GitOps and live Argo both had automatic sync disabled. The live daemon remained at `sha-ae18e241` with 1/1 Ready on sumatrae, and the frontend at `sha-495ee4c` with 2/2 Ready. [Declarative manual sync](../../gitops/app-of-apps/robson-prod.yml) · [Argo CD sync policy](https://argo-cd.readthedocs.io/en/stable/user-guide/auto_sync/)

The candidate window starts on December 17 at 17:00 UTC (14:00 Brasília). December 21 is the fallback date. The certificate deadline is December 31 at 23:00 UTC (20:00 Brasília).

Before release, obtain fresh review of the exact PR head and passing CI, confirm the December digests, and recheck tiger's fit and Argo comparison against the intended revision. Admission requires 15 consecutive minutes of healthy direct API and native etcd checks on all three control-plane servers, complete scrape coverage and no API 5xx or etcd errors. An active or ambiguous hook, an unhealthy control-plane check, a mismatch in reviewed digests or missing operator authorization holds the rollout. Merge, sync and any SQL are distinct operator decisions. The Spot change is a separate rollout.
