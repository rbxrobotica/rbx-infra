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

### Por que as chamadas Codex pós-rollout foram 100% GPT-6 Luna

- O ledger do Mint tem **42** tentativas pós-rollout (todas
  `codex_turn_metadata`, `gpt-6-luna`, provider status `200`, liquidadas, sem
  fallback/replay); as 26 observadas no recorte inicial eram a mesma sequência
  contínua entre 20:35:52 e 22:09:54 UTC de 2026-12-31.
- Todas as 42 chamadas vieram de **uma única thread ativa**
  `01a2c6ae-ee7e-7c30-8a58-7473f1e8ace2` (provider `thalamus-auto`, título
  "visani enviou novas mensagens"). No SQLite de afinidade do PVC havia um pin
  legado de `gpt-6-luna` para `thread:01a2c6ae...`, migrado para a chave
  tenant-scoped no primeiro acesso pós-rollout; o banco tem 2.240 pins
  (1.248 Luna / 992 DeepSeek).
- `router.py:plan` aplica **precedência de afinidade**: se há pin, retorna o
  modelo fixado e **não executa classificador nem considera DeepSeek**. O pin
  é gravado por `thread`, `previous_response_id` e IDs de itens/respostas, para
  preservar continuidade de contexto. As 42 chamadas não mostram ausência de
  chave DeepSeek (as chaves DeepSeek/OpenAI/Mistral estão montadas no Mint) nem
  política de custo escolhendo Luna por requisição; a causa estrutural é o pin
  de thread, não uma classificação recente repetida.
- O evento exato que criou o pin original não pode ser reconstruído dos logs
  antigos porque o bridge anterior não registrava `route_class` /
  `classifier_source` por tentativa; o código anterior também preferia Luna
  para classificação `bounded` e fixava o resultado. Para tornar isso
  auditável sem alterar o roteamento, foi adicionado `audit_event` seguro
  `route_selected` com `route_id`, `route_class`, `classifier_source`,
  `candidate_models` e `selected_model` (sem prompt/headers/conteúdo).
- **Decisão:** preservar afinidade por continuidade; não migrar threads
  pinadas silenciosamente. A adequação DeepSeek vs Luna (qualidade/custo) será
  medida na campanha Verentir; threads novas podem ser usadas para comparar
  rotas sem quebrar a thread ativa. Qualquer política futura de rebalanceamento
  precisa de rebind governado/auditado e avaliação, nunca fallback automático.

### OpenCode: caminho direto + Thalamus Auto (dual-path)

- O OpenCode local (2.6.7) mantém seus **providers diretos**
  (`api.deepseek.com`, `api.openai.com`, `api.mistral.ai`) e credenciais no
  credential store do OpenCode; não há `rbx-bridge` apontando o OpenCode para o
  Thalamus. O uso direto permanece explicitamente **não governado** (bypass do
  ADR-0502 para produtos/produção), preservado como caminho independente de
  desenvolvimento/manutenção/recuperação conforme ADR-0504.
- Foi adicionado no `~/.config/opencode/opencode.json` (com backup) o provider
  adicional `thalamus` / modelo `thalamus/thalamus-auto`, runtime
  OpenAI-compatible Responses (`POST /responses`), `baseURL`
  `http://127.0.0.1:18192` (Mint loopback) e token lido via
  `{file:~/.config/rbx-thalamus-desktop/client.token}` (0600), sem segredo
  inline. O `model` padrão continua o DeepSeek direto; a seleção de
  `thalamus/thalamus-auto` é explícita e não há fallback automático para
  provider direto. O launcher governado-only do `rbx-agent-bridge` não foi
  alterado.
- Validação local sem gasto: `opencode-cli models` lista os providers diretos e
  `thalamus/thalamus-auto`; teste isolado com mock HTTP confirmou que o
  OpenCode 2.6.7 resolve `{file:...}` e envia `POST /responses` com Bearer token
  do arquivo, sem logar segredo.
- **Validação governada real (sintética, autorizada nesta rodada):** em
  2026-12-31, `opencode-cli run --standalone --title ... --model
  thalamus/thalamus-auto "Responda somente OK, sem ferramentas."` em
  `XDG_DATA/STATE` isolados fez **uma** chamada `POST /responses` ao Mint
  loopback e retornou `OK` (HTTP 200). Auditoria do Mint: classifier
  `mistral-5-nano` status 200 (`62ac5d3e-4bfa-4a2e-b371-699e220ba4b9`) e
  execução `gpt-6-luna` status 200
  (`3c9f3684-02ff-4afc-9190-89258e9d2b08`), sem chamada direta a provedor e sem
  alterar a sessão ativa. Nenhuma migração de sessão foi feita.
- **Achado da validação real (governança/FinOps):** como o OpenCode envia
  headers de sessão (`x-opencode-session-id`, `x-opencode-session`,
  `x-session-id`, `x-session-affinity`) mas não `Idempotency-Key`/metadados
  Codex, o Mint em produção tratou a chamada como **ephemeral**: roteou e
  auditou, mas não criou reserva no ledger de exposição/request ledger. O PR
  #506 agora deriva identidade `opencode_session` dos headers validados +
  fingerprint canônico (retry idempotente, novo turno distinto, headers
  conflitantes rejeitados), com testes. **Ainda não está implantado em
  produção**: requer sync/deploy e repetição de uma chamada sintética antes de
  confiar em OpenCode governado para limites de exposição/budget; a chamada já
  feita não consumiu budget da campanha e não tem custo medido no ledger.
- Sessões reais: **7** em `opencode.db`, sem subagentes (`parent_id` nulo em
  todas). Snapshot de exportação FinOps de 2026-12-31:
  `client_reported_cost_total_micros = 1.323.545` (USD 1,323545 reportado pelo
  cliente, não fatura), dominado pela sessão longa `ses_d36c0262...`
  (`deepseek/deepseek-flash`, `outcome=succeeded`, **USD 1,320012** reportados;
  3.120.819 input, 675.681 output, 783.165 reasoning, 294.834.944 cache read;
  **14** compactions, **1.593** tool parts e **1.029** assistant messages no
  histórico anterior; 1 troca de modelo `provider.free-limit`/429 antes do
  DeepSeek pago). O total pode crescer enquanto a sessão ativa continuar em uso.
- O export read-only `scripts/export-opencode-client-cost.py` emite
  `client_reported_cost_micros` e `observed_usage` separados de
  `monitored_cost`, `billed_cost`, `reconciled_cost` e `billing_variance`
  (todos `null`); `reconciliation_status=unreconciled`. Documento e limites em
  `docs/runbooks/OPENCODE-DIRECT-FINOPS.md`; teste unitário adicionado ao CI.
- Ações pendentes (autorização separada): deployar o fix de identidade
  `opencode_session` no Mint e repetir uma chamada sintética para confirmar
  ledger/exposure cap; provisionar credencial/perfil dedicado do OpenCode no
  lugar do token desktop compartilhado; preservar a sessão ativa.

### Afinidade adaptativa (ADR-0505 + Verentir)

- ADR-0505 formaliza afinidade adaptativa: manter conversa como âncora de
  continuidade/cache; permitir reavaliação governada em fronteiras de tarefa
  com classificação Mistral Nano de contexto compacto, critérios econômicos
  objetivos (custo do classificador, custo de transferência/perda de cache,
  turnos restantes, histerese) e anti-thrashing (dwell mínimo, cooldown, máximo
  de switches, sem troca em tool loop/compactação/baixa confiança, sem retorno
  oscilante ao modelo anterior). Eventos duros (indisponibilidade, política,
  budget, capacidade) podem trocar para candidato elegível; sem candidato,
  fail-closed normal.
- **Não há migração silenciosa:** pins existentes e sessões ativas permanecem;
  o modo adaptativo será opt-in e inicialmente **shadow** (recomendação
  auditada sem alterar dispatch), após autorização. Nenhuma mudança de
  roteamento foi aplicada nesta rodada.
- Verentir preparou `adaptive-affinity.md` e o simulador offline
  `demo/desktop-router/affinity_policy.py` (+7 testes): classificação compacta
  Mistral 1.500/64 tokens custa ~USD 0,000177 (4.000/128 ~USD 0,000458;
  reserva cap ~USD 0,001798); exemplos de break-even DeepSeek→Mistral ~1 turno
  com 20k tokens/2k output vs ~8 turnos com 100k; DeepSeek→Luna em 300k tokens
  tem economia negativa no preço long-context; trace sintético ilustrativo
  mostrou pinned USD 0,03168 vs adaptativo USD 0,01832 com 1 switch (não é
  evidência de qualidade nem promessa de savings). Fases A (offline), B
  (shadow, sem chamadas extras) e C (A/B live exige budget separado) descritas;
  qualidade/custo serão medidos pelo Verentir antes de qualquer promoção.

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
- **Decisão sobre `bengal` (ADR-0010 lido integralmente):** manter o taint
  `rbx.io/os-pilot=ubuntu-2604:NoSchedule` e **não contar `bengal` no pool
  N-1 de produção/HA**. O ADR-0010 o declara piloto deliberado de Ubuntu 26.04
  com rollback por reinstalação; por isso workloads só entram por toleration,
  começando por canários stateless, e PVCs `local-path`/dados não podem ficar
  presos nele. `bengal` permanece utilizável apenas como alvo descartável de
  restore/PITR (R1–R3, sem retenção de dados de produção) e canários
  stateless tolerados. Remover o taint exige os critérios do piloto em 30/90
  dias, o controle diário de frota efetivamente instalado (`rbx-security#3`
  ainda aberto), dono de risco/rollback nomeados e gate de capacidade
  separado; mesmo com o taint removido, um pool de 3 nós (12 CPU/24 GiB) teria
  N-1 de 8 CPU/16 GiB e folga de apenas ~0,04 CPU/0,76 GiB após os requests
  atuais mais os pods de sistema do bengal (~30m/96Mi: 7,96 CPU/15,24 GiB) —
  insuficiente para os componentes HA planejados.

### Dimensionamento N-1 efetivo (gate 0, ADR-0503)

- Fórmula: `capacidade alocável sobrevivente - reservas sobreviventes >=
  requests atuais + incremento HA planejado + reserva de crescimento`. N-1
  significa perder o maior nó/domínio do pool schedulable; `jaguar` e `bengal`
  taintado não contam.
- Incremento HA estimado (medir requests reais no gate): 2 PgBouncer
  (~0,4 CPU/0,5 GiB) + 2 coordination API (~0,5 CPU/1,0 GiB) +
  exporters/backup (~0,3 CPU/0,5 GiB) = **~1,2 CPU/2,0 GiB**; reservas
  `kube-reserved=500m/2Gi` + `system-reserved=250m/512Mi` = **750m/2,5 GiB por
  worker** quando ativadas.
- Baseline atual + HA: ~7,93+1,2 = **9,13 CPU/17,14 GiB**. Com **2 workers
  dedicados 8 CPU/16 GiB** adicionados aos 2 atuais (4 CPU/8 GiB; o plano
  público equivalente oferece 8 CPU/24 GiB, excedendo o mínimo): pool bruto
  24 CPU/64 GiB; perdendo um nó 8/24, N-1 bruto 16 CPU/40 GiB; após reservas
  em 3 sobreviventes (2,25 CPU/7,5 GiB), utilizável **13,75 CPU/32,5 GiB** —
  sobram ~4,62 CPU/15,36 GiB; uma reserva de crescimento RBX de 30% (~2,4
  CPU/4,5 GiB) ainda cabe com ~2,2 CPU/10,86 GiB de margem.
- Adicionar apenas **2 workers 4 CPU/8 GiB** (pool de 4 nós) dá N-1 bruto
  12 CPU/24 GiB, mas após reservas o utilizável (9,75 CPU/16,5 GiB) fica
  abaixo dos ~17,14 GiB atuais+HA; esse tamanho exigiria redução de workloads,
  nós com mais memória ou adiamento de reservas e não é aceito como está.
- **Recomendação de gate:** contratar **2 workers 8 CPU/16 GiB** (ou
  equivalente comprovado) antes de qualquer HA de bridges; manter `bengal`
  fora do pool de produção; só ativar reservas após folga medida; remover
  gradualmente pods não essenciais dos control-planes ou dedicar workers;
  adicionar PDBs, `topologySpreadConstraints` e `podAntiAffinity`.
- PostgreSQL HA tem dimensionamento próprio fora do pool de apps: 3 nós de
  banco em domínios de falha distintos, mínimo 4 vCPU/8 GiB + NVMe local
  (preferir 4 vCPU/16 GiB ou 8 vCPU/16 GiB; footprint atual ~1,7 GiB de bancos
  e ~2 GiB RSS a ~90 conexões) + DCS etcd dedicado de 3 membros (mínimo
  2 vCPU/4 GiB cada, SSD de baixa latência, separado do etcd do k3s e de
  `jaguar`), com pgBackRest local/off-site; não contar esses nós como N-1 de
  apps. Gate deve medir antes de comprar e incluir custo/aprovação.
- **Comparação técnico-econômica** em
  `docs/runbooks/THALAMUS-INFRA-EXPANSION-COMPARISON-2026-12-31.md` (preços
  públicos Contabo de 2026-12-31, EUR sem VAT, modalidade 24 meses, câmbio
  ilustrativo EUR 1 = USD 1,0585): reutilizar máquinas RBX não fecha N-1
  (bengal continua fora; jaguar dedicado; sumatrae em manutenção); pacote
  recomendado com 2 workers apps Core VPS 8 equivalente (8/24/150GB NVMe,
  2×€12,70), 3 nós PostgreSQL HA Performance Plus 4 (4/8/150GB NVMe,
  3×€10,80), 3 membros DCS Core VPS 4 (3×€5,76) e rsync.net Standard 800GB
  (USD 12/mês) custa **€86,42 ≈ USD 91,47/mês** de infraestrutura sem VAT,
  antes de operação estimada em 4–8 h/mês (€200–400/mês a €50/h ilustrativo).
  Alternativa com workers Performance Plus 8: €117,02 ≈ USD 123,86/mês.
  Revalidar contrato/fatura/VAT/câmbio e horas reais antes de comprar.
- Proteger o control-plane: não rodar 57 pods de workload no mesmo nó do
  etcd; monitorar `slow fdatasync`, latência de apiserver/etcd, PSI e leases
  do kubelet; manter um nó por vez em manutenção (`cordon`/`drain`, quórum
  2/3). Não repetir kubectl de listagem completa em massa durante saturação.
- Monitoramento: alertas `RBXNodeCPUHigh` / `RBXNodeMemoryAvailableLow`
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
- **Compatibilidade revisada com o Thalamus:** o adapter usa transações
  explícitas e `SELECT ... FOR UPDATE` dentro de transação, sem
  `PREPARE`/`EXECUTE` SQL, `LISTEN`, advisory locks ou `SET` persistente; as
  chamadas `query`/`execute` com `&str` do `tokio-postgres` preparam
  statements nomeados (`sN`) e os fecham no drop, então o PgBouncer deve ser
  **>= 1.21** com tracking explícito (`max_prepared_statements=200`; o role
  agora asserta a versão e escreve o parâmetro). SCRAM-SHA-256 funciona com
  `NoTls` e `userlist.txt` 0600 em texto claro (cliente e backend), mas o
  tráfego continua sem TLS (risco residual documentado). O pool r2d2 usa
  `test_on_check_out(true)` explícito + validação `simple_query` e timeout de
  5s para descartar conexões mortas após restart/failover do PgBouncer; após
  DDL executar `RECONNECT thalamus` no admin. Migrações seguem diretas em
  `:5432` com `thalamus_migrator`.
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

## 6. ADR-0503/0504/0505 e HA efetiva

- ADR-0503 atualizada (PR no `rbx-governance`) com evidência pós-rollout:
  N-1 inexistente, fórmula de dimensionamento N-1 com reservas e crescimento
  de 30%, decisão explícita de manter `bengal` taintado/fora do pool de
  produção (apenas drill descartável/canário stateless tolerado), PostgreSQL
  host único sem pgBackRest, dimensionamento de 3 nós de banco + DCS etcd
  dedicado de 3 membros fora do pool de apps, PgBouncer fase 1 com
  prepared-statement tracking >= 1.21, bridges em GitOps, métricas/alertas e
  critérios concretos para PostgreSQL HA (Patroni/etcd ou operador
  equivalente, réplica síncrona, PgBouncer em par, pgBackRest
  local+offsite), coordination API com fencing token, backfill SQLite e
  espalhamento multi-nó somente após N-1.
- ADR-0504 criada (PR no `rbx-governance`) para o dual-path do OpenCode:
  preserva providers diretos como recuperação explícita não governada, adiciona
  `thalamus/thalamus-auto` via Mint loopback com seleção explícita e sem fallback
  silencioso, mantém o launcher governado-only do `rbx-agent-bridge` intacto e
  separa custo reportado pelo cliente de billed/reconciled.
- ADR-0505 criada (PR no `rbx-governance`) para afinidade adaptativa:
  continuidade/cache como padrão, classificação Mistral compacta em fronteiras
  de tarefa, critérios objetivos de troca (K/P_transfer/S_turn/turnos
  restantes/histerese), anti-thrashing, hard triggers, auditoria sem conteúdo,
  shadow mode e nenhuma migração silenciosa de pinos/sessões existentes. O
  protocolo de avaliação e o simulador offline estão no Verentir
  (`adaptive-affinity.md`, `affinity_policy.py`, 7 testes).
- Nenhuma alteração de produção de HA foi aplicada; as ADRs permanecem
  Proposed/draft até ratificação/autorização das fases.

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
    route_rejected, admission_rejected, route_selected)` agrupadas por
    tenant/model/status; `route_selected` traz `route_class`,
    `classifier_source`, `candidate_models` e `selected_model` para auditar
    afinidade vs classificação sem conteúdo; e SQL em `run_ledger` para
    `outcome_unknown=true`,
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
- **Tarifa oficial do Mistral 5 Nano obtida em 2026-12-31** na documentação
  oficial (`https://docs.mistral.ai/inference/pricing`, Standard/global USD/M
  tokens): input **USD 0,105**, cached input **USD 0,0125**, output
  **USD 0,300**; não há tarifa publicada de cache write (cobrado
  conservadoramente à taxa de input); regional EU +10% não incluído e exigiria
  novo snapshot. Implementado no price book `thalamus-conservative-2026-12-31-v2`
  em `request_ledger.TARIFFS` (`mistral-standard-2026-12-31`) e em
  `router.cost_observation`; reserva conservadora por tentativa de execução
  Mistral ≤ USD 0,004056 (32 KiB/2048 tokens) e por classificação ≤
  USD 0,001798 (16 KiB/256 tokens). Um modelo realmente sem tarifa continua
  fail-closed (`exposure_pricing_unavailable`) e há teste com
  `unpriced-model`. A tarifa é snapshot de exposição/monitoramento, não
  evidência de faturamento; aprovação explícita do operador para a campanha e
  para liberar os 600.000 micros da cota Mistral continua pendente.
- **Aplicabilidade validada (2026-12-31):** a credencial Mistral montada no
  Mint chamou `GET https://api.mistral.ai/v1/models` com HTTP 200 (71 modelos,
  incluindo `mistral-5-nano`); o endpoint é **global** (`api.mistral.ai`, sem
  upcharge regional; `api.eu/api.us` são +10% e exigem snapshot próprio); o
  classificador usa Chat Completions síncrono Standard (`service_tier` ausente
  → `standard_only`; Priority exige entitlement e Batch é assíncrono com 50%
  de desconto, não usados). A chamada sintética governada do OpenCode teve
  classifier `mistral-5-nano` HTTP 200, confirmando credencial/modelo/modalidade.
  Mistral 5 Nano é **Public Preview**, então disponibilidade/tarifa devem ser
  rechecadas antes da campanha; isso valida tarifa/acesso, não fatura.
- Plano de budget atualizado em
  `verentir/openspec/changes/desktop-model-routing-evaluation/budget.md`:
  teto proposto `budget_limit = 5,000,000 micros USD (USD 5.00)`, executável
  em **USD 3,60** até aprovação explícita do snapshot Mistral (apenas execução
  DeepSeek 1,8M + Luna 1,8M; a cota de classificação 800k depende da cadeia
  Mistral-primary e não pode ser rotulada como Luna-only; os 1,4M restantes
  ficam bloqueados), sub-limites por fase/modelo, reservas conservadoras, sem
  retry automático de `outcome_unknown`, e nenhuma inferência paga até
  autorização explícita.
- **Validação com provedores simulados:** rodados `test_router`,
  `test_request_ledger`, `test_p2_failover`, `test_rollout_check` e
  `test_gitops_render_sync` no desktop-router (87 testes OK; incluem exposure
  cap compartilhado, atomicidade concorrente, fail-closed unpriced, idempotência,
  não-retry de `outcome_unknown`, fallback e identidade `opencode_session`),
  `test_governed` do Verentir (4 testes OK; mock de budget/lease negado antes
  de qualquer chamada), `test_affinity_policy` (7 testes OK; modelo de custo,
  cache/transferência, break-even, anti-thrashing e simulação) e
  `test_budget_math` (1 teste OK; pior caso de reservas vs alocações e teto
  executável 3,6M/5,0M). A chamada
  sintética real do OpenCode foi feita via Mint (ver seção 1); repetir após
  deploy do fix de ledger e antes de qualquer campanha que dependa de exposure
  cap.
- **Conciliação FinOps do OpenCode direto:** `scripts/export-opencode-client-cost.py`
  lê `~/.local/share/opencode/opencode.db` em modo read-only e exporta
  `client_reported_cost_micros`/`observed_usage` do cliente; `monitored_cost`,
  `billed_cost`, `reconciled_cost`, `billing_variance` e `paid_amount` ficam
  `null`, com `reconciliation_status=unreconciled`. Snapshot local: 7 sessões,
  USD 1,323545 reportados pelo cliente; nada disso é fatura. Runbook em
  `docs/runbooks/OPENCODE-DIRECT-FINOPS.md`; teste unitário incluído no CI.

## 9. Autorizações operacionais consolidadas (não executadas nesta rodada)

1. **GitOps/sync:** revisar e mergear os PRs desta rodada; autorizar ArgoCD
   manual sync sem prune de `llm-gateway` e `thalamus` (adoção dos gateways
   no GitOps; atualização dos alertas). O sync dos gateways mudará os hashes
   dos ConfigMaps e os probes de Cauê, causando rollout controlado.
2. **Sessões OpenCode:** o provider adicional `thalamus/thalamus-auto` já foi
   configurado localmente com backup, validado por mock e por **uma chamada
   sintética real** via Mint (ver seção 1), preservando providers diretos e a
   sessão ativa. Autorizar deploy/sync do fix de identidade `opencode_session`
   (PR #506) e **uma** nova chamada sintética para confirmar request ledger/
   exposure cap; provisionar credencial/perfil dedicado do OpenCode no lugar do
   token desktop compartilhado, sem alterar a sessão ativa.
3. **Capacidade/N-1 e HA:** autorizar contratação/ingresso de **2 worker nodes
   8 CPU/16 GiB** (ou equivalente comprovado; 2×4/8 não fecha N-1 com reservas
   e HA planejados) em domínios de falha adequados, com inventário/taints;
   baseline econômico Core VPS 8 equivalente (~€25,40/mês sem VAT) ou
   Performance Plus 8 (~€56/mês) — ver comparação técnico-econômica; manter
   `bengal` taintado/fora do pool de produção conforme ADR-0010 (apenas alvo
   descartável de restore/PITR e canários stateless tolerados); autorizar
   PostgreSQL HA dedicado (3 nós de banco + DCS etcd dedicado de 3 membros,
   estimativa recomendada ~€49,68/mês sem VAT) em orçamento separado;
   autorizar ativação de reservas `kube-reserved/system-reserved` em
   `tiger`/`altaica` somente após a folga; autorizar manutenção de nós com
   `cordon`/`drain`/PDB e um nó por vez. Validar preços/fatura/VAT/câmbio e
   horas reais de operação antes de contratar.
4. **pgBackRest/WAL/PITR:** autorizar criação da pass key
   `rbx/backup/pgbackrest-cipher` (custódia dupla), execução do playbook
   `pgbackrest.yml` em `jaguar`, restart controlado do PostgreSQL para ativar
   `archive_mode`, primeiro full backup, habilitação de timers, configuração
   off-site rsync.net e execução dos drills R1–R3 em alvo descartável/`bengal`
   com evidência redigida.
5. **PgBouncer:** autorizar a criação da senha de admin
   `rbx/thalamus/pgbouncer-admin-password` no pass, instalação/ativação do role
   `pgbouncer` em `jaguar` (porta 6432/UFW somente IPs k3s; pacote >= 1.21
   com `max_prepared_statements=200`), validação de auth SCRAM/prepared
   statements em ambiente descartável, redirecionamento do Endpoint
   `thalamus-postgres` para 6432, canário sintético e expansão faseada por
   banco/serviço após medição de pico; após migrações DDL, `RECONNECT
   thalamus` no admin.
6. **Observabilidade:** autorizar deploy de `postgres_exporter`/exporter
   PgBouncer e endpoint/coletor de métricas dos bridges, além de dashboards
   e alertas de conexões/circuit/retry/disconnect/outcome_unknown/monitored
   cost; alertas KSM já estão no PR.
7. **Verentir/FinOps:** aprovar explicitamente o budget de USD 5.00 e o
   snapshot tarifário oficial `mistral-standard-2026-12-31` já implementado e
   validado para a credencial/região global/modalidade Standard Chat
   Completions (revalidar Public Preview antes da campanha); congelar
   casos/rubricas/thresholds; autorizar a simulação no endpoint governado e só
   depois a campanha real, mantendo o teto executável de **USD 3,60** (apenas
   execução DeepSeek/Luna) até a aprovação explícita do snapshot Mistral (que
   libera classificação + execução Mistral, USD 5,00). Autorizar a fase B
   (shadow) da afinidade adaptativa no Verentir/Thalamus, sem chamadas extras e
   sem migrar sessões; qualquer fase C live exige budget separado. A
   conciliação de custo do OpenCode direto permanece separada
   (`client_reported_cost`/`observed_usage`) de `billed_cost`/`reconciled_cost`.
