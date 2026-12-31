# Thalamus — estabilização pós-rollout, capacidade, HA e FinOps (2026-12-31)

**Status:** investigação read-only e artefatos de repositório preparados nesta
rodada; nenhuma mutação de produção foi executada nesta rodada. Mudanças de
produção (GitOps sync, PgBouncer, pgBackRest/WAL/restart, novos nós, OpenCode
governado e campanha Verentir) estão listadas nas autorizações consolidadas.

## 1. Validação de sessões reais (Codex e OpenCode)

### Codex (via gateway Mint)

- `~/.codex/config.toml` usa `model_provider = "thalamus"`,
  `model = "thalamus-auto"`, `base_url = "http://127.0.0.1:18192/"` e
  `request_max_retries = 0`, `stream_max_retries = 0` (sem retries automáticos
  potencialmente cobráveis no cliente).
- Estado local: **52 threads** — 30 com provider `thalamus`, 10 históricas em
  `openai` e 12 históricas em `zai`; 2 threads arquivadas; 52 rollouts JSONL.
  Sessões antigas continuam íntegras e acessíveis.
- Subagentes: 2 arestas de spawn (`1 open`, `1 closed`), incluindo a thread
  `01a2c8f7-...` (subagente Linnaeus filho de `01a2c6af-...`) com provider
  `thalamus`.
- Compaction: **42 registros `compacted`** no histórico local; o mais recente
  ocorreu em **2026-12-31T22:04:20Z** na thread ativa
  `01a2c6ae-...` (provider `thalamus`), que continuou atualizando até
  ~22:10Z. Não houve `turn_aborted`/stream error nos rollouts recentes (1
  `turn_aborted` histórico em todo o acervo).
- Logs do pod Mint após o rollout (`kubectl logs deployment/mint-deepseek`):
  **26** `desktop_ingress` / `admission_admitted` /
  `idempotency_admitted` / `provider_dispatch_recorded` / `attempt_settled` /
  `request_finished`; **26/26** provider status `200` (modelo roteado:
  `gpt-6-luna`), **26** dispatch receipts únicos e **26** release receipts
  únicos; `max_queue_wait_ms=304.7`, `unmatched_ingress=[]`,
  `violations=[]`. Os 909 `401 /models` são sondagens sem credencial, não
  ingressos de inferência (audit confirma zero dispatch).
- Conclusão: sessões Codex antigas, subagente, compaction e o fluxo
  pós-rollout funcionam pelo Mint sem duplicação/desconexão observada.

### OpenCode (achado de governança)

- O OpenCode local (2.6.7) está configurado com **providers diretos**
  (`api.deepseek.com`, `api.openai.com`, `api.mistral.ai`) em
  `~/.config/opencode/opencode.json`; não há `rbx-bridge` em execução apontando
  o OpenCode para o Thalamus/Mint. Portanto as sessões OpenCode reais atuais
  **não passam pelo Thalamus** (bypass do ADR-0502) e o gasto direto não entra
  no `run_ledger`/monitoramento do Thalamus.
- Sessões reais: **7** em `opencode.db` — 1 sessão longa ativa
  (`ses_d36c0262...`, 2026-12-30 23:18 → 2026-12-31 22:21 UTC, modelo
  `deepseek/deepseek-flash` direto, custo registrado pelo cliente
  **USD 1.003467276**; 2.764.341 input, 589.500 output, 242.246.144 cache
  read; **14** mensagens de compaction, **1.593** partes de tool, **1.029**
  mensagens assistant, `outcome=succeeded`; 1 troca de modelo
  `provider.free-limit`/429 no provedor gratuito antes de migrar para o
  DeepSeek pago). Sessões antigas: 5 smoke/checks em `/tmp` com DeepSeek,
  Luna e Mistral (1 falha Mistral sem tokens; demais sucesso).
- Compaction e tool loops do OpenCode funcionaram no cliente, mas não há
  validação live do caminho OpenCode → `rbx-agent-bridge` → Thalamus; o
  contrato 2.6.7 já capturado em `rbx-agent-bridge` cobre compaction/streaming
  apenas contra mock local.
- Ação necessária (autorização local/operacional): ativar o bridge/rota
  OpenCode para o gateway (ou configurar o provider `thalamus` no OpenCode),
  preservando a sessão atual; executar um teste sintético mínimo via bridge e
  comparar logs/ledger. Não alterar a sessão em curso sem janela combinada.
- Sessões OpenCode não possuem subagentes (`parent_id` nulo em todas as 7).

## 2. Saturação do Tiger, kubelet/etcd e capacidade N-1

### Evidência atual (snapshot read-only)

| Nó | Capacidade | Requests CPU/Mem | Pods/observação |
|---|---|---|---|
| `tiger` | 4 CPU / 8 GiB | 3930m (98%) / 7208Mi (90%); limits 29.3 CPU (733%) / 23.5GiB (295%) | 57 pods; control-plane+etcd; Litellm, Mint, Cauê, policies e muitos apps |
| `altaica` | 4 CPU / 8 GiB | 4000m (100%) / 7932Mi (99%) | `thalamus-server`; 2 pods de sistema listados; saturado |
| `sumatrae` | 3,25 CPU / 4,88 GiB allocatable | 1290m (39%) / 4614Mi (94%) | taint `rbx.io/maintenance:NoSchedule`; reservas kube/system ativas (`500m/2Gi`, `250m/512Mi`) |
| `bengal` | 4 CPU / 8 GiB | 30m (0%) / 96Mi (1%) | taint `rbx.io/os-pilot:NoSchedule`; ocioso |
| `jaguar` | 8 CPU / 24 GiB | 460m (5%) / 1568Mi (6%) | taint `robson.io/dedicated:NoSchedule`; PostgreSQL compartilhado + analytics |

- Durante o incidente de 2026-12-31, `tiger` apresentou PSI de CPU
  `some avg10≈97%`, load1 até ~38, `etcd` com `slow fdatasync` (~1,6s) e
  `ReadIndex` timeouts, kubelet com `Failed to update lease`/timeout de status
  de pods, eviction em massa e `NotReady`. O `k3s` de `tiger` foi reiniciado
  para recuperar o nó; a fila de status do kubelet levou ~15 min para drenar.
- Só `tiger` e `altaica` são schedulable sem taint; a soma de requests
  (7,93 CPU / 15,14 GiB) excede a capacidade de qualquer nó sobrevivente
  (4 CPU / 8 GiB). **Não existe N-1**: a perda de `tiger` ou `altaica` deixa
  dezenas de pods `Pending`.
- O arquivo `bootstrap/ansible/reliability.yml` só ativa reservas
  (`kube-reserved`/`system-reserved`/`eviction-hard`) em `sumatrae`
  (`rbx_reliability_reservations_enabled: true`); `tiger`/`altaica` não têm
  reserva e podem ser consumidos por workloads até o starvation do
  kubelet/etcd.
- O `bengal` está ocioso (4 CPU/8 GiB) mas é o piloto Ubuntu 26.04 taintado;
  `jaguar` tem folga (8 CPU/24 GiB) mas deve permanecer dedicado ao PostgreSQL
  e analytics. A capacidade física existe, porém está isolada por taint.

### Recomendação de capacidade (gate N-1)

1. **Adicionar capacidade schedulable antes de qualquer HA de bridges:** no
   mínimo **2 nós worker 4 CPU/8 GiB** (ou 1 nó 8 CPU/16 GiB + realocação)
   além dos atuais; com reservas de 750m/2,5Gi por nó, o pool precisa de
   ~16 CPU/32 GiB para suportar a perda de um nó com os requests atuais.
2. Alternativa de curto prazo: avaliar remover o taint `rbx.io/os-pilot` de
   `bengal` para overflow controlado (decisão separada; ele é o piloto de
   rollback de OS) ou reduzir requests/mover workloads não críticos; **não**
   colocar workloads de usuário em `jaguar` (PostgreSQL/analytics).
3. Só depois de haver folga: ativar `kube-reserved=500m/2Gi`,
   `system-reserved=250m/512Mi` e `eviction-hard` em `tiger`/`altaica`
   (`bootstrap/ansible/reliability.yml`), remover gradualmente pods não
   essenciais dos control-planes ou dedicar workers, e adicionar PDBs,
   `topologySpreadConstraints` e `podAntiAffinity`.
4. Proteger o control-plane: não rodar 57 pods de workload no mesmo nó do
   etcd; monitorar `slow fdatasync`, latência de apiserver/etcd, PSI e leases
   do kubelet; manter um nó por vez em manutenção (`cordon`/`drain`, quórum
   2/3). Não repetir kubectl de listagem completa em massa durante saturação.
5. Monitoramento: alertas `RBXNodeCPUHigh` / `RBXNodeMemoryAvailableLow`
   adicionados em `apps/prod/thalamus/thalamus-observability-prometheusrule.yml`.

## 3. pgBackRest, arquivamento WAL e PITR

### Estado atual

- `jaguar` **não tem pgBackRest instalado** (sem binário, `/etc/pgbackrest`,
  `/var/lib/pgbackrest` ou timers); `rbx/backup/pgbackrest-cipher` **não existe**
  no pass local; off-site (`rsync.net Zurich`) está desabilitado.
- `archive_mode`/WAL archiving não estão ativos; o único backup atual é o dump
  lógico `thalamus-pre-rollout.dump` (restore validado localmente), que cobre
  apenas o banco `thalamus`, não os demais bancos de `jaguar` nem PITR.
- O papel Ansible `bootstrap/ansible/roles/pgbackrest` e o runbook
  `docs/runbooks/PGBACKREST-BACKUP.md` já existem e estão alinhados à ordem
  segura (stanza antes do drop-in de archiving; restart humano na fase 2).

### Plano de implantação (não executado nesta rodada)

1. **Pré-requisitos:** criar `pass rbx/backup/pgbackrest-cipher` (64 chars)
   com dois custodiantes; confirmar `df -h /var/lib` (42 GiB livres; bancos
   somam ~1,7 GiB; prever ~3 fulls comprimidos + 2 semanas de WAL); confirmar
   pacote `pgbackrest` no Ubuntu 24.04 e acesso SSH de saída ao rsync.net
   (quando habilitado); registrar janela de restart do PostgreSQL (segundos a
   ~1 min de impacto em ZITADEL/PDNS; não reiniciar em pico).
2. **Fase 1 — instalar sem impacto:** rodar
   `ansible-playbook pgbackrest.yml -i inventory/hosts.yml` (instala/hold,
   escreve `/etc/pgbackrest/pgbackrest.conf` 0600, cria stanza local, instala
   drop-in `rbx-pgbackrest-archiving.conf` com `archive_mode=on`,
   `archive_command='pgbackrest --stanza=jaguar archive-push %p'`,
   `archive_timeout=60s` e timers). Verificar que `SHOW archive_mode` ainda
   indica o estado anterior e que o restart está pendente.
3. **Fase 2 — janela de restart controlada:** `systemctl restart
   postgresql@16-main`; confirmar `SHOW archive_mode = on`, logs sem erro de
   `archive-push` e `pgbackrest --stanza=jaguar check`.
4. **Fase 3 — primeiro full e timers:** `pgbackrest --stanza=jaguar --type=full
   backup`; confirmar `pgbackrest info` com full + faixa de WAL; timers full
   domingo 03:00, diff diário 03:00; monitorar `archive-push` e espaço.
5. **Fase 4 — off-site:** provisionar conta rsync.net Zurich, preencher
   `pgbackrest_offsite_*`, gerar chave ed25519 dedicada, registrar fingerprint
   hex sha256 e seed de um full no repo2; validar `check` e `info`.
6. **Fase 5 — restore/PITR drill (obrigatório antes de declarar backup):**
   - **R1 (restore full local):** restaurar o último full em instância
     descartável/`bengal` (nunca produção), iniciar em porta privada; validar
     `schema_migrations` (0001–0010), contagens de `audit_events`, `runs`,
     `run_ledger`, `sessions`, e uma linha de auditoria conhecida; registrar
     RTO/RPO e hash/ID do backup.
   - **R2 (PITR):** selecionar um par de timestamps reais de transações de
     produção (duas linhas de `audit_events` com `created_at` próximos), antes
     do drill; restaurar dois alvos com `recovery_target_time` usando o WAL
     arquivado da produção e verificar que a linha anterior existe e a
     posterior está ausente no alvo mais antigo. Uma marcadora criada apenas
     na instância descartável não entra no WAL arquivado e não exercita PITR.
     Registrar evidência de `pg_controldata`/recuperação e RPO observado
     (<= 60s de archive_timeout + cópia).
   - **R3 (off-site):** repetir R1 a partir do repo2 com a chave de restore
     (sem credenciais de produção no alvo); comparar checksum/contagens;
     apagar a instância/segredos temporários e anexar evidência redigida ao
     registro de auditoria.
   - Critérios de parada: falha de `check`, WAL ausente, restore com contagem
     divergente ou RTO acima do acordado; não declarar PITR/HA até R1–R3
     passarem e o alerta de backup atrasado existir.

## 4. PgBouncer governado (plano + artefato Ansible)

- Baseline medido em `jaguar` (snapshot read-only 2026-12-31): ~91 conexões
  totais em regime normal; `thalamus_app` 20 idle, `economicus` 11, `plausible`
  11, `rbx_ledger_staging_app` 7, `zitadel` 7, `robson_testnet` 5, `pdns` 5,
  `rbx_market_graph_app` 4, `rbx_comms` 4, `robson` 4, `langfuse` 3, `cms` 2;
  `max_connections=300`, `thalamus_app rolconnlimit=60`, keepalive 60/10/3.
- Implementação preparada (não aplicada): `bootstrap/ansible/roles/pgbouncer`
  + `bootstrap/ansible/pgbouncer.yml`, fase 1 somente banco `thalamus`:
  transaction pooling, `listen_port=6432`, `auth_type=scram-sha-256`, userlist
  0600 gerada do pass; limites iniciais `max_client_conn=120`,
  `default_pool_size=20`, `reserve_pool_size=5`, `max_db_connections=25`,
  `server_idle_timeout=60`, `query_wait_timeout=5`, `client_idle_timeout=0`,
  keepalives 60/10/3, UFW assert ativo e somente IPs k3s; admin `pgbouncer`
  usa pass `rbx/thalamus/pgbouncer-admin-password`;
  backend cap abaixo do role limit 60. Plano detalhado e matriz por serviço em
  `docs/runbooks/PGBOUNCER-GOVERNED-POOLING.md`.
- Sequência: instalar PgBouncer em `jaguar` sem restart do PostgreSQL → validar
  health/`SHOW POOLS` → redirecionar `thalamus-postgres` Endpoints para
  `:6432` (mudança separada) → canário sintético → expandir por banco/serviço
  com medição de pico de 7 dias e caps por serviço. Rollback: reverter
  Endpoints para `:5432` e parar PgBouncer; PostgreSQL não é alterado.

## 5. Gateways desktop no GitOps

- Implementado nesta rodada em `apps/prod/llm-gateway/desktop-router/` e
  adicionado ao `apps/prod/llm-gateway/kustomization.yml`:
  - Deployments Mint/Cauê com ConfigMapGenerator `mint-deepseek-code-<hash>` e
    `thalamus-caue-code-<hash>` (inclui `serve.json`), scripts gerados por
    `render.py` e teste `test_gitops_render_sync.py` no CI para impedir drift;
  - Mint mantém RollingUpdate `maxUnavailable: 0/maxSurge: 1`, grace 630s,
    probes e PDB; Cauê ganhou **startupProbe + readinessProbe** em
    `127.0.0.1:8080/readyz` e mantém Recreate; sidecar Tailscale ainda pode
    encerrar antes do drain (limitação documentada).
  - Services, ServiceAccount, PDB e NetworkPolicies existentes foram trazidos
    para o overlay; PVCs `local-path` e Secrets permanecem pré-requisitos
    fora do GitOps (não são recriados/substituídos pelo sync).
- Rollout/rollback descritos em `apps/prod/llm-gateway/desktop-router/README.md`:
  Mint primeiro (`preflight --expect-rendered` + `audit`), Cauê depois
  (verificação manual de `/readyz`); rollback por revert do commit/sync e
  restauração do `routes.pre-rollout.sqlite` somente com réplicas paradas.

## 6. ADR-0503 e HA efetiva

- ADR atualizada (PR no `rbx-governance`) com evidência pós-rollout: N-1
  inexistente (tiger/altaica em 98–100% de requests; bengal/jaguar taintados),
  PostgreSQL host único sem pgBackRest, PgBouncer fase 1, bridges em GitOps,
  métricas/alertas e critérios concretos para PostgreSQL HA (Patroni/etcd ou
  operador equivalente, réplica síncrona, PgBouncer em par, pgBackRest
  local+offsite), coordination API com fencing token, backfill SQLite e
  espalhamento multi-nó somente após N-1.
- Nenhuma alteração de produção de HA foi aplicada; a ADR permanece
  Proposed até ratificação/autorização das fases.

## 7. Observabilidade

- Adicionado `apps/prod/thalamus/thalamus-observability-prometheusrule.yml`
  (incluído no kustomization do thalamus): alertas para restarts/unavailability
  de `thalamus-server`, policies, falha/ausência/atraso do CronJob de
  manutenção, pods de bridge não prontos/reiniciando, CPU >90% e memória
  disponível <8% nos nós.
- Cobertura ainda dependente de exporters/coleta (não instalada nesta rodada):
  - **conexões/limites:** `postgres_exporter`/`SHOW` (ou endpoint de métricas do
    PgBouncer) com `pg_stat_activity` por role/state e `max_connections`;
    alertar em >70%/90% do orçamento e em `exposure_pricing_unavailable`;
  - **circuit breakers/retries/desconexões/outcome_unknown/gastos:** eventos
    estruturados `audit_event` já emitidos pelos bridges (Mint/Cauê) e
    Thalamus logs; necessário exporter de logs/métricas (ou endpoint `/metrics`
    nos bridges) antes de alertas Prometheus; consultas de referência:
    `audit_event.event in (provider_dispatch_recorded, attempt_settled,
    delivery_interrupted, idempotency_outcome_unknown, circuit_open,
    route_rejected, admission_rejected)` agrupadas por tenant/model/status, e
    SQL em `run_ledger` para `outcome_unknown=true`,
    `monitored_cost_micros IS NULL`/`pricing_basis='unpriced'`, e custo
    monitorado por modelo/usuário/tenant/sessão (nunca somar monitored com
    billed/reconciled).
- Backlog de implementação: exporter PostgreSQL/PgBouncer + `/metrics` dos
  bridges + dashboards; alertas de falha do CronJob já cobertos acima.

## 8. FinOps e campanha Verentir

- Mantido o vocabulário ADR-0031 (`budget_limit`, `budget_reservation`,
  `budget_available`, `observed_usage`, `estimated_cost`, `monitored_cost`,
  `billed_cost`, `paid_amount`, `reconciled_cost`, `unattributed_billed_cost`,
  `billing_variance`); nunca somar monitored/billed/reconciled nem criar zero
  para `unpriced`/`outcome_unknown`.
- Achado: no `desktop-router`, `mistral-5-nano` não tem tariff no price book
  (`estimate_exposure`/`cost_observation` retornam `unpriced`/`unknown`); com
  exposure cap ativo o bridge falha fechado
  (`exposure_pricing_unavailable`). A campanha Verentir não pode executar
  Mistral pago/medido até um snapshot tarifário datado ser fornecido.
- Plano de budget preparado em
  `verentir/openspec/changes/desktop-model-routing-evaluation/budget.md`:
  teto proposto `budget_limit = 5,000,000 micros USD (USD 5.00)` para a
  campanha, sub-limites por fase/modelo, reservas conservadoras por tentativa
  (`max_output_tokens=2048`, payload limitado), fail-closed para `unpriced`,
  sem retry automático de `outcome_unknown`, e nenhuma inferência paga até
  autorização explícita. Simulações de harness são permitidas sem custo.

## 9. Autorizações operacionais consolidadas (não executadas nesta rodada)

1. **GitOps/sync:** revisar e mergear os PRs desta rodada; autorizar ArgoCD
   manual sync sem prune de `llm-gateway` e `thalamus` (adoção dos gateways
   no GitOps; atualização dos alertas). O sync dos gateways mudará os hashes
   dos ConfigMaps e os probes de Cauê, causando rollout controlado.
2. **Sessões OpenCode:** autorizar janela para configurar/ativar
   `rbx-agent-bridge`/provider Thalamus no OpenCode e executar **um** teste
   sintético mínimo (custo mínimo; sem retries) para validar o caminho
   governado; preservar a sessão atual.
3. **Capacidade/N-1:** autorizar contratação/ingresso de 2 worker nodes
   4 CPU/8 GiB (ou 1×8 CPU/16 GiB) com inventário/taints; avaliar remoção
   controlada do taint de `bengal`; autorizar ativação de reservas
   `kube-reserved/system-reserved` em `tiger`/`altaica` somente após a folga;
   autorizar manutenção de nós com `cordon`/`drain`/PDB e um nó por vez.
4. **pgBackRest/WAL/PITR:** autorizar criação da pass key
   `rbx/backup/pgbackrest-cipher` (custódia dupla), execução do playbook
   `pgbackrest.yml` em `jaguar`, restart controlado do PostgreSQL para ativar
   `archive_mode`, primeiro full backup, habilitação de timers, configuração
   off-site rsync.net e execução dos drills R1–R3 em alvo descartável/`bengal`
   com evidência redigida.
5. **PgBouncer:** autorizar a criação da senha de admin
   `rbx/thalamus/pgbouncer-admin-password` no pass, instalação/ativação do role
   `pgbouncer` em `jaguar` (porta 6432/UFW somente IPs k3s), validação de auth
   SCRAM em ambiente descartável, redirecionamento do Endpoint
   `thalamus-postgres` para 6432, canário sintético e expansão faseada por
   banco/serviço após medição de pico.
6. **Observabilidade:** autorizar deploy de `postgres_exporter`/exporter
   PgBouncer e endpoint/coletor de métricas dos bridges, além de dashboards
   e alertas de conexões/circuit/retry/disconnect/outcome_unknown/monitored
   cost; alertas KSM já estão no PR.
7. **Verentir/FinOps:** aprovar o budget explícito de USD 5.00 da campanha,
   fornecer o snapshot tarifário conservador do Mistral 5 Nano (sem o qual
   Mistral fica fail-closed), congelar casos/rubricas/thresholds e autorizar a
   execução da campanha somente após os PRs e o harness isolado passarem.
