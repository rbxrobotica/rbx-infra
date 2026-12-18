# Runbook: Umami (consent-based visit analytics for iteruno.com)

**Status: not deployed.** The manifests are proposed. Nothing runs until the steps
below are done and the Argo CD Application is synced by hand.

- Manifests: `apps/prod/umami/`
- Argo CD Application: `gitops/app-of-apps/umami.yml` (manual sync)
- Upstream: `ghcr.io/umami-software/umami:3.5.1`, pinned by index digest in `kustomization.yml`
- Site side: `rbxrobotica/iteruno`, decision D-63 (`site/static/analytics.js`,
  `site/deploy/nginx.conf`, `site/src/lib/conteudo/analise.js`)

## Why a second analytics tool

iteruno.com counts every visit in aggregate in the existing Plausible
(`plausible.rbxsystems.ch`), with no cookie and no identifier. The owner also asked
for each visitor's path through the site. Plausible has no per-visit timeline, and
its documentation forbids pseudonymous user IDs. Umami has both: a session view and
`umami.identify()`. The site loads Umami **only after the visitor accepts** the
consent notice, and then identifies the visit with a random ID kept in the browser.

## How traffic flows

The visitor's browser only talks to `iteruno.com`. The site's nginx proxies inside the
cluster:

| Site path | Upstream |
| --- | --- |
| `POST /api/event` | `http://plausible.plausible.svc.cluster.local/api/event` (aggregate, every visit) |
| `GET /js/u.js` | `http://umami.umami.svc.cluster.local/script.js` (tracker, after consent) |
| `POST /api/send` | `http://umami.umami.svc.cluster.local/api/send` (events, after consent) |

The nginx resolves those names per request through the pod's nameserver, so it
starts even when Umami does not exist yet. When an upstream does not answer, the
site answers 204 and the page is unaffected. `X-Forwarded-For` keeps the visitor's
IP first, which both tools use to count visitors and neither stores. Cookies are not
forwarded. `umami.rbxsystems.ch` is the dashboard only.

## Bring-up

1. **Postgres.** On the shared instance (`161.97.147.76`, jaguar), create the role
   `umami` and the database `umami`, owned by it. Keep the password in `pass`.
2. **Secret.** Create `rbx-ia-br/umami-secrets` from `pass` with:
   - `DATABASE_URL=postgresql://umami:<pw>@umami-postgres:5432/umami`
   - `APP_SECRET=$(openssl rand -base64 48)`
3. **DNS.** Apply `infra/terraform/dns/rbxsystems_ch.tf` (record `umami.rbxsystems.ch`).
   Do this **after step 5**: until the default password is changed, the dashboard must
   not be reachable from outside.
4. **Sync.** Sync the `umami` Application in Argo CD. The first boot applies every
   migration; watch `kubectl -n umami logs deploy/umami` until it serves
   `/api/heartbeat`.
5. **Default account.** Umami starts with `admin` / `umami`. Change it right away
   through a port-forward (`kubectl -n umami port-forward svc/umami 3000:80`,
   then http://localhost:3000). Keep the new password in `pass`.
6. **Website.** In the dashboard, add the website `iteruno.com` (domain
   `iteruno.com`). Copy its ID into `site/src/lib/conteudo/analise.js`
   (`umamiSite`) in `rbxrobotica/iteruno`. That PR turns on the consent notice,
   the footer "rever escolha" button and the level-2 text of the privacy policy.
7. **Plausible.** Register the site `iteruno.com` in Plausible. Add the goals
   `Contato: e-mail`, `Contato: WhatsApp`, `Chamada: Conhecer o Primeiro Agente`,
   `Chamada: Marcar a primeira conversa gratuita`, `Contato: assunto escolhido`
   and `Contato: formulário enviado`, so the custom events show in the dashboard.

## Verifying

- Aggregate (Plausible): count rows, as in [PLAUSIBLE-BRINGUP.md](PLAUSIBLE-BRINGUP.md).
  A 202 from `/api/event` proves nothing on its own.
- Detailed (Umami): accept the notice on iteruno.com in a normal browser, browse two
  pages, and look for the session under the website's "Sessions" view.

## Retention and backup (open)

- **Retention.** Umami deletes nothing on its own. The site's privacy policy will
  state the period the owner chooses (proposal: 12 months). That needs a scheduled
  `DELETE` of `website_event` and `session` rows older than the period, not written yet.
- **Backup.** The fleet's backup jobs use one image per app (`plausible-backup`,
  `comms-backup`), built from this repository. Umami needs its own, or a generic
  Postgres one: a follow-up. Until then its data shares jaguar's failure domain with
  no archive.
