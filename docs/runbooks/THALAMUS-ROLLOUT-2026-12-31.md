# Thalamus rollout P0/P1/P2 — preparação e procedimento (2026-12-31)

**Status:** preparado, **não executado**. Nenhum comando de mutação,
deploy, sync, migração ou backup em produção foi rodado nesta rodada.
Todo passo marcado **[AUTORIZAÇÃO]** exige aprovação operacional explícita
na mensagem vigente do operador. A investigação de causa raiz dos restarts de
2026-12-30 está em
[`THALAMUS-RESTART-ROOT-CAUSE-2026-12-30.md`](THALAMUS-RESTART-ROOT-CAUSE-2026-12-30.md).

## 1. Estado real observado (somente leitura, 2026-12-31)

### Git / ArgoCD / live

| Componente | Git `main` | ArgoCD | Live observado |
|---|---|---|---|
| `llm-gateway` Application | `b5614d0` | **OutOfSync** (manual sync) | `Namespace/llm-gateway` difere em labels/annotations; recursos restantes Synced |
| `thalamus` Application | `b5614d0` | **OutOfSync** (manual sync) | `ConfigMap/thalamus-policy` sem `public-presence-copy`; `CronJob/thalamus-maintenance` sem `timeZone: Etc/UTC` e `startingDeadlineSeconds: 600`; `Deployment/thalamus-server` Synced em `sha-bc7ca57` |
| `thalamus-server` | `thalamus-core/main` = `2861e61` (inclui PR #27 / migração 0008) | — | 1/1 em `altaica`, imagem `ghcr.io/rbxrobotica/thalamus-core:sha-bc7ca57` (**anterior ao PR #27**), 36 restarts; último erro de startup: `durable audit store configured but unreachable: connection pool error: timed out waiting for connection`; eventos de readiness `context deadline exceeded` |
| `mint-policy` / `caue-policy` | fora do GitOps | — | 1/1 cada; `mint-policy` com 26 restarts pelo mesmo erro de conexão ao PostgreSQL; `caue-policy` sem restarts |
| `mint-deepseek` | não gerenciado pelo ArgoCD | — | 2/2 em `tiger`, RollingUpdate `maxUnavailable: 0`, grace 630s, readiness exec; ConfigMap `mint-deepseek-code-p2-529cf0d` **desatualizado** (hash live `2f84e9…`, render atual `5dc166…`; faltam `admission_deadline`, `session_reservation_conflict`, `local_admission_queue_full`, `legacy` e todo P1/P2) |
| `thalamus-caue` | não gerenciado pelo ArgoCD | — | 1/1 em `tiger`, Recreate, sem readiness probe, grace 30s; ConfigMap `thalamus-caue-code` **desatualizado** (hash `4773c0…` vs render `a95dc1…`; falta `GracefulDrain`, P0/P1/P2) |
| PVCs de afinidade | — | — | `mint-deepseek-route-affinity` e `thalamus-caue-route-affinity`: 1Gi RWO `local-path` amarrados ao nó `tiger` |
| PostgreSQL | — | — | Serviços `thalamus-postgres` e `litellm-postgres` apontam para `161.97.147.76:5432` (`jaguar`) via Endpoints sem selector; host único. `thalamus_app` tinha `rolconnlimit=25` e TCP keepalive 0 (causa dos crash loops após reboot); mitigado em 2026-12-31 (limite 60, keepalive 60/10/3). `max_connections=300` ativo após restart controlado em 2026-12-31. pgBackRest **não instalado**; dump lógico pré-rollout verificado. `thalamus-maintenance` último job OK em `2026-12-30T23:15:32Z` |
| Storage class | — | — | apenas `local-path` (RWO, `WaitForFirstConsumer`); não há RWX no cluster |

### Nós e capacidade

- `altaica` 4 CPU/8 GiB, memória ~84% em uso (hospeda `thalamus-server`, `langfuse`).
- `tiger` 4 CPU/8 GiB, memória ~75%, CPU ~38% (hospeda `litellm`, `mint-deepseek` ×2, `thalamus-caue`, `thalamus-*` policies e PVCs).
- `sumatrae` 4 CPU/8 GiB, memória reportada >100% (nó de manutenção/tainted, recebe ArgoCD/observabilidade).
- `jaguar` 8 CPU/24 GiB, tainted `robson.io/dedicated=analytics`, hospeda PostgreSQL externo e analytics.
- Nenhum Deployment de gateway/Bridge tem `topologySpreadConstraints`; Mint e Cauê dependem do mesmo nó (`tiger`) pelos PVCs RWO.

### Preflight dos gateways (`rollout_check.py preflight`)

- Mint e Cauê: `status = pending-rollout`, `errors = 0`, warnings de storage single-node; Cauê warning de ausência de readiness probe e grace curto.
- Ambos os perfis autorizam `deepseek-flash`, `gpt-6-luna`, `mistral-5-nano` nas policies vivas (`mint-desktop-policy-tcff5khm52`, `caue-desktop-policy`).
- Logs amostrados dos gateways atuais mostram apenas receipts `audit … dispatch … status 200` (Cauê com um `GET /models 401 no_bearer` benigno); os ConfigMaps antigos não emitem o conjunto estruturado completo de eventos P0/P1/P2, limitando diagnóstico de 403/429/503/desconexões. A coleta estruturada passa a existir após o rollout.

### Divergências que exigem ação

1. **Thalamus Core imagem/schema**: Git tem PR #27 (migração 0008) e o PR atual de recuperação/FinOps (0009/0010); live ainda roda `sha-bc7ca57` (pré-#27) e não tem as migrações 0008+.
2. **GitOps pendente**: sincronizar `thalamus-policy` (workflow `public-presence-copy`) e `thalamus-maintenance` (`timeZone`, `startingDeadlineSeconds` e recuperação de runs `executing` após 0009).
3. **Gateways fora do GitOps**: ConfigMaps/deployments de Mint e Cauê são geridos manualmente; os ConfigMaps atuais precedem P0 completo e todo P1/P2. ConfigMaps antigos órfãos existem no namespace (`mint-deepseek-code-72hbf68ch8`, `g59ch6tt85`).
4. **Confiabilidade do PostgreSQL e causa dos restarts**: logs do PostgreSQL confirmaram `too many connections for role "thalamus_app"` (limite 25) de 12:00:29 a 15:26:45 UTC, após reboots forçados de `tiger` (11:51 UTC) e `altaica` (13:31 UTC) deixarem conexões TCP half-open por ~2 h (`tcp_keepalives=0`); na mesma janela o limite global `max_connections=200` também foi esgotado (`SQLSTATE 53300` em `rbx-identity`, `langfuse`, `rbx-cms`). Mitigação aplicada em 2026-12-31: limite do role 60, keepalive 60/10/3; `max_connections=300` ativo após restart controlado; dump lógico verificado; **pgBackRest ausente em `jaguar`** (gap de PITR registrado). Ver [`THALAMUS-RESTART-ROOT-CAUSE-2026-12-30.md`](THALAMUS-RESTART-ROOT-CAUSE-2026-12-30.md).
5. **HA**: gateways/PVCs e PostgreSQL são single-node (`tiger` e `jaguar`); ver `docs/runbooks/THALAMUS-SHARED-COORDINATION-ASSESSMENT.md`.

## 2. Compatibilidade entre versões

### Thalamus Core (imagem + migrações)

- Migrações 0008/0009/0010 são aditivas ou substituem índices/view:
  - `0008`: remove índice global de idempotência e cria índices escopados + colunas `source_system`/`idempotency_fingerprint`. A imagem antiga continua consultando `WHERE idempotency_key = $1` (funciona sem o índice, porém perde a unicidade global e pode ficar lenta em volume alto). Aplicar a migração imediatamente antes do restart curto do servidor; evitar tráfego concorrente de criação de sessão durante a troca.
  - `0009`: adiciona `execution_claimed_at` e índice parcial; a imagem antiga ignora a coluna. O novo servidor usa a coluna para recuperar claims antigos como `outcome_unknown`.
  - `0010`: recria a view `run_ledger` com aliases canônicos `monitored_cost_*`, `billed_cost_* = NULL`, `reconciled_cost_* = NULL` e `cost_projection_version`. A imagem antiga não lê as novas colunas; consumidores existentes de `cost_micros` continuam funcionando.
- Rollback da imagem para `sha-bc7ca57` é compatível com o schema novo (imagem antiga ignora colunas extras), mas runs já recuperados como `outcome_unknown` permanecem terminais e não são reexecutados automaticamente. Rollback completo do banco exige restaurar o backup pré-migração.
- A imagem nova requer build com o merge do PR de recuperação/FinOps (`thalamus-core`): `newTag` atualizado para `sha-4c82e49` (merge do PR #28, inclui 0008–0010).

### Desktop gateways Mint/Cauê (ConfigMap renderizado)

- O render atual (P0+P1+P2) contém 72 testes locais (59 P0/P1 + 13 P2); somente stdlib Python + `libcrypto` já presente na imagem `python:3.12-slim-bookworm` (usado apenas se replay for habilitado).
- Tabelas SQLite novas (`request_ledger`, `request_attempts`, `exposure_limits`, `shared_slots`, `shared_conversations`) são aditivas; o código antigo não as usa. O código novo mantém compatibilidade com linhas de afinidade antigas via migração lazy.
- Rollback para ConfigMap antigo: restaurar o backup SQLite pré-rollout se for necessário preservar afinidade/ledger de sessões criadas durante a janela; o código antigo não lê afinidade tenant-scoped criada pelo novo.
- Mint tem 2 réplicas no mesmo PVC RWO/nó; o rollout deve ser `maxUnavailable: 0` (já configurado). Cauê é `Recreate` sem readiness probe: janela de indisponibilidade manual; o sidecar Tailscale pode encerrar antes do gateway.
- `rbx-agent-bridge` (OpenCode) é local, não é implantado no cluster; depende do Thalamus com PR #27 para sessão idempotente durável. Atualizar o Bridge local depois do Thalamus; credenciais sem `client_app_id` caem em fallback não durável (warning).

## 3. Sequência recomendada de rollout

### Fase A — pré-condições e backups (somente leitura + cópias autorizadas)

1. Rodar localmente a suíte completa:
   - `rbx-infra`: `python3 -B -m unittest test_router test_request_ledger test_p2_failover test_rollout_check` (72+8 testes; `render.py mint|caue` compila).
   - `thalamus-core`: `cargo test --workspace --all-features`, clippy, fmt e integração PostgreSQL 16 descartável (22 testes).
2. **[AUTORIZAÇÃO]** Salvar backups operacionais:
   - `kubectl -n thalamus get deploy,cm,cronjob` (YAML) e `apps/prod/thalamus` manifests revisados;
   - `kubectl -n llm-gateway get deploy mint-deepseek thalamus-caue -o yaml` e ConfigMaps/policies conforme `rollout_check.py preflight <perfil>` imprime em `backup.commands`;
   - copiar `routes.sqlite` de cada PVC para `routes.pre-rollout.sqlite` (comando de backup dentro do pod; requer autorização);
   - confirmar backup/restore em `jaguar`: pgBackRest **não está instalado** (gap registrado); o dump lógico pré-migração do banco `thalamus` foi gerado em `/home/psyctl/merovelis/backups/thalamus-rollout-20261231/thalamus-pre-rollout.dump`, com SHA-256 e restore verificado em PostgreSQL descartável (não faz PITR; requer instalação do pgBackRest em follow-up);
   - confirmar que `thalamus-maintenance` não está ativo durante a migração e registrar `schema_migrations` atual.
3. **[AUTORIZAÇÃO]** Confirmar saúde do PostgreSQL (`jaguar`) e a causa dos restarts: conexões ativas por role/application, `max_connections`, `rolconnlimit`/keepalive de `thalamus_app`, ausência de restart/lock em andamento, logs de 2026-12-30 12:02–13:50 UTC e logs dos hosts para a origem dos reboots. Confirmar também que não há reboot/manutenção de nó programado para a janela de rollout. Não prosseguir enquanto o orçamento de conexões ou a manutenção de hosts representar risco de novo crash loop.
4. Revisar autorização explícita para cada operação da Fase B/C (lista na seção 5).

### Fase B — Thalamus Core + PostgreSQL (ordem)

**Gate de imagem:** o `newTag` deste PR é `sha-4c82e49` (merge do PR #28,
contém 0008–0010, heartbeat/lease, recuperação `outcome_unknown` e probe
direto de conexão PostgreSQL). As migrações 0009/0010, o comportamento
`run_outcome_unknown`/recuperação, o heartbeat/lease de runs e o probe direto
de conexão PostgreSQL vêm do PR #28 do thalamus-core; o merge e o build
`build-image` já foram concluídos. O heartbeat usa `THALAMUS_RUN_HEARTBEAT_SECONDS` (default
60 s, limitado a metade de `THALAMUS_STALE_RUN_SECONDS`, default 900 s), então
execuções longas legítimas não são varridas como `outcome_unknown`; o CronJob
diário continua recuperando apenas leases sem heartbeat há mais de 15 min.
Nunca aplique `apps/prod/thalamus/deploy.yml` isolado com `kubectl apply -f`;
use ArgoCD ou `kubectl apply -k apps/prod/thalamus`.

1. **[AUTORIZAÇÃO]** Aplicar migrações com credencial `thalamus_migrator` (nunca usar `thalamus_app` para DDL) via imagem nova `thalamus-migrate` / `THALAMUS_MIGRATE_DATABASE_URL`; como gate, verificar `schema_migrations` e confirmar `0008` **e**, se a imagem já incluir o PR #28, `0009`/`0010`, imediatamente antes do restart em janela de baixa carga. **Ordem obrigatória:** a `0009` só pode ser aplicada imediatamente antes de subir a imagem do PR #28 (com heartbeat/lease); não deixe a `0009` conviver com a imagem antiga nem instale o CronJob de recuperação antes da imagem nova estar saudável. O risco de inverter a ordem é o SQL de manutenção de 15 min marcar como `outcome_unknown` um run legítimo >15 min executado pela imagem antiga (sem heartbeat). (Na primeira etapa, aplicar somente 0008; não sincronizar ainda o CronJob com recuperação se 0009 não estiver aplicada — o SQL tem guarda `DO`, mas o comportamento novo só existe com a imagem do PR #28.)
2. **[AUTORIZAÇÃO]** Sincronizar o Application `thalamus` (manual sync, sem `--prune`) ou `kubectl apply -k apps/prod/thalamus`: imagem do SHA correspondente (ver gate acima), `deploy.yml` (strategy `maxUnavailable: 0/maxSurge: 1`, `startupProbe` e probes com folga secundária: readiness timeout 5 s, liveness timeout 5 s; imagem pinada), `thalamus-policy` (inclui `public-presence-copy`), `maintenance-cronjob.yml` (UTC + startingDeadlineSeconds + recuperação de `outcome_unknown`; o SQL só executa o UPDATE se `execution_claimed_at` existir e respeita o heartbeat). O limiar de 15 min do CronJob é canônico para o default `THALAMUS_STALE_RUN_SECONDS=900`; se essa variável for alterada, atualizar o SQL do CronJob no mesmo change. O SQL do CronJob ignora `execution_claimed_at IS NULL` (claims da imagem antiga durante a transição) e só recupera leases renovados pela imagem nova; runs legados sem heartbeat ficam para o startup/lazy recovery da imagem nova após a janela de stale.
3. Verificar: pod 1/1, sem novos restarts; `/readyz` retorna `ready`, `durable_audit: true`, `audit_reachable: true`; `/healthz` 200; logs sem `fatal`; `ConfigMap/thalamus-policy` e `CronJob` sem diff funcional; ArgoCD `thalamus` deve ficar Synced (ou apenas drift de labels ignorado); executar um teste governado mínimo conforme política com credencial delegada (requer autorização de inferência) e verificar lifecycle/audit.
4. **[AUTORIZAÇÃO]** Atualizar os Deployments `mint-policy` e `caue-policy` (fora do ArgoCD) para a mesma imagem nova do PR #28, após backup dos manifests e com o `thalamus-server` saudável; validar `/readyz`/`/healthz`, logs sem `fatal` e ausência de regressão de restart. Esses pods usam o mesmo binário `thalamus-core` e passam a ter heartbeat, recuperação `outcome_unknown` e probe direto de conexão.
5. Validar comportamento de run interrompido (somente com a imagem do PR #28): claim antigo é recuperado como `outcome_unknown` e retry recebe `409 run_outcome_unknown` sem chamada ao backend (teste local cobre; verificação em produção apenas sintética autorizada).

### Fase C — Gateways desktop (Mint, depois Cauê)

1. **[AUTORIZAÇÃO]** Gerar os scripts atuais com `render.py mint` e `render.py caue`; criar ConfigMaps versionados (ex.: `mint-deepseek-code-p1p2-<sha>` / `thalamus-caue-code-p1p2-<sha>`) e aplicar o patch de drain P2 no Mint se ainda não presente (`p2-mint-drain-patch.yml`; manter `maxUnavailable: 0`, `terminationGracePeriodSeconds: 630`, readiness exec).
2. **[AUTORIZAÇÃO]** Atualizar referência do volume nos Deployments e reiniciar:
   - Mint primeiro (2 réplicas RollingUpdate, verificar ambas Ready e `rollout_check.py preflight mint --expect-rendered` sem erros; manter uma réplica antiga durante a janela).
   - Cauê depois (Recreate; anotar pod UID anterior/novo, janela manual; verificar `gateway` + Tailscale e `rollout_check.py preflight caue --expect-rendered`).
3. Manter replay **desligado** (`THALAMUS_RESPONSE_REPLAY` ausente/`0`, sem `THALAMUS_RESPONSE_KEY`) e sem cap de exposição novo salvo aprovação; ambos usam o mesmo SQLite de afinidade/ledger.
4. **[AUTORIZAÇÃO para tráfego sintético]** Exercitar uma requisição controlada por perfil e validar `rollout_check.py audit mint|caue` nos logs: `admission_rejected` sem dispatch, receipts únicos, resposta 200; verificar `X-Idempotency-Request-Id` e `/readyz` (storage `ok`, coordination stats, unresolved_requests 0).
5. Validar continuidade: thread Codex existente, tool loop, compaction OpenCode (quando aplicável), desconexão/cancelamento e retry idempotente; nunca repetir inferência com desfecho `outcome_unknown`.

## 4. Rollback

- **Gateways (Mint/Cauê)**: restaurar Deployment/ConfigMap/policy anteriores salvos na Fase A e reiniciar; se o novo bridge já escreveu afinidade/ledger, restaurar `routes.pre-rollout.sqlite` conforme necessário (o código antigo não lê afinidade tenant-scoped). Registrar indisponibilidade do Mint (rolling reverso) ou Cauê (Recreate).
- **Thalamus server**: reverter imagem para `sha-bc7ca57` e sincronizar o deployment; schema aditivo novo pode permanecer (imagem antiga ignora colunas/views extras), mas estado `outcome_unknown`/ledger FinOps não será lido pela imagem antiga. Se for necessário rollback de banco, restaurar o dump/pgBackRest pré-migração com autorização; não executar DDL destrutivo fora do procedimento aprovado.
- **CronJob**: restaurar manifesto anterior se a recuperação de runs não puder rodar (mas manter `timeZone`/`startingDeadlineSeconds` é desejável).
- **Critério de parada**: readiness/falha de migração/erros de DB/erros de resume de sessão; não prosseguir para Cauê se Mint não passar em todas as verificações.

## 5. Autorizações operacionais necessárias (não executadas)

- Acesso read-only aos hosts (`journalctl`, `/var/log/apt`, `unattended-upgrades`) e ao PostgreSQL de `jaguar` (`pg_stat_activity`, `SHOW max_connections`, logs, `pgbackrest info`/`check`), para fechar a causa dos reboots e validar backup/conexões.
- Leitura/uso de credenciais de migrador (`thalamus_migrator`) e execução de migrações 0008/0009/0010 no PostgreSQL de produção.
- Criação/atualização de backups (YAML, dump PostgreSQL, cópia `routes.sqlite` dentro dos pods).
- `kubectl apply`/ArgoCD sync de recursos em `thalamus` e `llm-gateway` (imagem, probes, policy, CronJob, ConfigMaps e Deployments dos gateways).
- Restart/rollout de `thalamus-server`, `mint-deepseek` e `thalamus-caue`.
- Testes sintéticos que gerem inferência real/cobrável ou acessem credenciais de provedores.
- Mitigação de capacidade de conexões do PostgreSQL compartilhado (PgBouncer, limites por role/serviço ou ajuste de `max_connections` com memória medida), e política/janela de manutenção de nós com drain/PDB antes de novos reboots.
- Alterações de secrets, DNS, kubeconfig, ou qualquer operação fora desta lista.

## 6. Próximos passos após o rollout

1. P1: monitorar taxas de 403/429/503/desconexões/compaction e validar recuperação de runs `executing` em produção; acompanhar P1/P2 `outcome_unknown` e reconciliar exposição.
2. P2: executar a avaliação de coordenação compartilhada (`THALAMUS-SHARED-COORDINATION-ASSESSMENT.md`) e decidir ADR sobre PostgreSQL compartilhado vs storage RWX; eliminar dependência de `tiger`/`jaguar` únicos.
3. P3: evoluir conciliação de faturamento (billed/reconciled) e dashboards por modelo/tenant/sessão com cobertura de `NULL`/unknown.
4. P4: rodar campanha Verentir de avaliação dos três modelos com orçamento autorizado, preservando a cadeia Mistral → Luna → regras determinísticas.

## 7. Execução do rollout em 2026-12-31

- **Merges/build:** PRs `thalamus-core #28` (`4c82e491`), `rbx-infra #504`
  (`dc692035`), `rbx-governance #112` e `verentir #16` mergeados; `build-image`
  do `thalamus-core` concluiu com sucesso (`sha-4c82e49`).
- **Backups:** dump lógico `/home/psyctl/merovelis/backups/thalamus-rollout-20261231/thalamus-pre-rollout.dump`
  com SHA-256 e restore verificado em PostgreSQL descartável; manifests de
  `thalamus`/`llm-gateway` salvos; SQLite `routes.pre-rollout.sqlite` criado
  nos PVCs de Mint e Cauê.
- **PostgreSQL:** `ALTER ROLE thalamus_app CONNECTION LIMIT 60`; tuning
  `max_connections=300`, `tcp_keepalives_idle=60`, `interval=10`, `count=3`
  aplicado e PostgreSQL reiniciado de forma controlada em ~19:34 UTC. Após o
  restart: `max_connections=300`, keepalive 60/10/3 em sessão TCP, ~62
  conexões, sem esgotamento. pgBackRest continua ausente (gap de PITR).
- **Migrações:** `thalamus-migrate` (binário da imagem/merge `4c82e49`) aplicou
  `0008_idempotency_scoping`, `0009_run_execution_recovery` e
  `0010_run_ledger_finops` com `thalamus_migrator` (~20:22–20:23 CET);
  `schema_migrations` confirma 0001–0010 e `run_ledger` tem 42 linhas; nenhum
  run estava `executing` antes/depois.
- **Thalamus Core/policies:** ArgoCD `thalamus` sincronizado para `main`
  `dc692035` (Synced); `thalamus-server` atualizado para
  `ghcr.io/rbxrobotica/thalamus-core:sha-4c82e49` com strategy
  `maxUnavailable: 0/maxSurge: 1` (o pod de surge ficou Pending por capacidade;
  o pod antigo foi removido de forma controlada para liberar espaço),
  `/readyz` retornou `ready` com `durable_audit=true`, `audit_reachable=true`,
  `identity_reachable=true`; `thalamus-policy` inclui `public-presence-copy`;
  CronJob atualizado (`Etc/UTC`, `startingDeadlineSeconds: 600`, recovery
  `outcome_unknown`). `mint-policy` e `caue-policy` atualizados manualmente
  para `sha-4c82e49` e 1/1 Ready.
- **Gateways:** `mint-deepseek` atualizado para ConfigMap
  `mint-deepseek-code-p1p2-5dc16638` em RollingUpdate `maxUnavailable: 0` (2/2
  Ready); `thalamus-caue` atualizado para ConfigMap
  `thalamus-caue-code-p1p2-a95dc142` (inclui `serve.json` do Tailscale) em
  Recreate (2/2 Ready, `/readyz` 200). `rollout_check.py preflight
  mint/caue --expect-rendered` retornou `rolled-out`, `errors=0` (apenas
  warnings conhecidos de `local-path`/probe do Cauê).
- **Teste sintético:** uma chamada Mint `/responses` com `deepseek-flash`
  retornou HTTP 200, `output_text="OK"`, correlation id
  `2bac3ffce16b10f18905b5711626e48f`; `rollout_check.py audit mint` confirmou
  1 `desktop_ingress`, 1 `admission_admitted`, 1 dispatch e 1 release sem
  violações/duplicatas. Cauê não recebeu tráfego sintético; readiness em :8080
  confirmada manualmente.
- **Incidente colateral:** durante a janela, o nó `tiger` ficou `NotReady`
  (kubelet/etcd sob saturação de CPU), houve eviction/restart em massa de pods
  e o `k3s` de `tiger` foi reiniciado para recuperar o nó; os workloads e os
  pods Thalamus/Mint/Cauê foram recuperados antes da conclusão. A capacidade
  N-1 continua sendo gate P2/ADR-0503.
