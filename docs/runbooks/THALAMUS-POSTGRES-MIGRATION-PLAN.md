# Thalamus — estratégia de migração do ledger SQLite para PostgreSQL HA (ADR-0506)

**Status:** **estratégia e gates apenas** (2027-01-02). Nenhuma migração,
dual-write, mudança de schema em produção ou contratação foi executada. A
migração depende de autorização explícita do operador e dos gates de
capacidade/HA da **Infra-resiliência** (ADR-0503, ADR-0506,
`THALAMUS-HA-CAPACITY-REQUIREMENTS.md`). Até lá, o SQLite endurecido é o
modo interino single-node documentado em `THALAMUS-LEDGER-STORAGE.md`.

## 1. Objetivo e invariantes

Substituir o ledger/coordenação SQLite local por **PostgreSQL HA atrás de uma
API de coordenação autenticada**, sem perder:

- identidade idempotente canônica (`request_id` hash tenant/cliente/chave +
  fingerprint), replay cifrado AES-256-GCM com AAD=`request_id`, retenção
  <=900 s e limite 128 MiB;
- exposição/FinOps ADR-0031 (`reserved_micros`, `actual_micros`,
  `settlement_state`, `monitored_cost` separado de billed/reconciled);
- **zero dispatch duplicado** sob retry concorrente, perda de lease, restart,
  failover e partição; `outcome_unknown` nunca é reenviado automaticamente;
- classificação de entrega (`delivered`/`interrupted`) independente de
  conclusão do provedor;
- isolamento multi-tenant/usuário, filas/limites e circuit breaker;
- rotação de chaves de resposta sem indisponibilidade de replay.

Não-objetivos da primeira migração: roteamento adaptativo/live ou mudanças de
UX. O armazenamento de ciphertext grande deve ser avaliado já na Fase 1
(separar blobs do caminho transacional/objeto/compressão) por causa da
recorrência P0; a decisão final depende de benchmark/custo.

## 1.1 Gatilho de antecipação (recorrência P0 em 2027-01-02 ~18:17 UTC)

A recorrência de contenção de lock SQLite (detalhes em
`THALAMUS-LEDGER-STORAGE.md` §1.1 e ADR-0506) — segundo P0 de persistência no
mesmo dia — ativa a recomendação de **antecipar a preparação da migração**:

- Concluir os gates de Fase 0 com prioridade (N-1/CPU do `tiger`, PostgreSQL
  HA/DCS/PgBouncer/PgBackRest/PITR) e autorizar o início da Fase 1
  (schema/coordination API/fencing/testes) em paralelo, sem migrar produção.
- Incluir no desenho da Fase 1 o desacoplamento dos BLOBs grandes de resposta
  (~2 MiB/resposta) do caminho transacional principal (armazenamento
  dedicado/objeto/compressão) e teste de contenção sob CPU/IO pressionados;
  apenas trocar SQLite por PostgreSQL mantendo um único writer/locks longos
  não elimina a causa de saturação de CPU/I/O do nó.
- Definir gatilho operacional: nova falha P0 de persistência que afete
  requests em produção => congelar novas funcionalidades/tenants e escalar
  orçamento/capacidade para executar a migração; não fazer cutover emergencial
  sem HA, fencing, backfill/reconciliação e rollback aprovados.

## 2. Estado observado do SQLite (produção, 2027-01-02)

- Mint: `thalamus_storage_database_bytes=139,669,504`, `page_count=34099`,
  `freelist_count=32923` (`auto_vacuum=0`), WAL `0` em repouso,
  `storage_up=1`, `expired_responses=0`, `thalamus_ready=1`; resposta
  cifrada/limites/rotação ativos. O arquivo não encolhe após purge; o
  freelist (~128 MiB de páginas livres) é reutilizado; PVC 1 GiB com alerta
  em 800 MiB (`RBXThalamusDesktopDatabaseLarge`).
- Cauê: ~1.9 MiB, `storage_up=1`, `expired_responses=0`.
- Contenção/escrita: `RequestLedger.snapshot()` e `readyz` abrem transações
  curtas; manutenção purga em transações isoladas e faz checkpoint passivo.
  Carga local simulada (2027-01-02) não mostrou erro de WAL/I/O nem dispatch
  duplicado; o incidente de purge em massa (`disk I/O error`) foi mitigado por
  lotes pequenos (ADR-0506). O limite de escrita/IOPS do `local-path` em
  `tiger` e o RPO/RTO de HA continuam não comprovados.
- Fora do escopo interino: dois nós escrevendo o mesmo SQLite, fencing
  transacional entre réplicas e sobrevivência à perda do nó/volume.

## 3. Arquitetura alvo (ADR-0503/0506)

1. **PostgreSQL HA dedicado** (Patroni/etcd ou equivalente gerenciado
   aprovado), PgBouncer em par, pgBackRest/WAL/PITR/off-site, backup/restore
   drill R1–R3; nunca usar `jaguar` host único como HA.
2. **Coordination/ledger API** stateless (≥2 réplicas em nós distintos,
   PDB/anti-affinity) atrás de Service privado. Gateways Python chamam a API
   autenticada (mTLS/token de serviço, timeouts/retry limitado idempotente);
   nenhum driver PostgreSQL embutido no bridge.
3. **Schema relacional versionado** (migrations forward-only com revisão e
   rollback de aplicação):
   - `requests` espelha `request_ledger` (PK `request_id`, tenant, client,
     `user_label`, `session_hash`, `key_source`, fingerprint, state,
     `owner`, `fencing_token`, `lease_expires`, response cifrado/expiração/
     status/kind, `dispatch_started`, motivos/status finais, delivery state/
     attempts/delivered_at, timestamps);
   - `attempts` espelha `request_attempts` (PK request_id/attempt_id,
     tenant, model, route_id, `route_class`, `classifier_source`,
     `attempt_index`, state, dispatch, provider_status/outcome, reserved/
     actual micros, currency, pricing/settlement basis, cost_json, timestamps);
   - `exposure_caps`, `affinity`, `replays`, `callbacks`, `key_owners`,
     `circuits`, `shared_slots`, `shared_conversations`, `ledger_probe`;
   - colunas de fencing/epoch monotônico (`fencing_token BIGINT`) e row locks
     (`SELECT ... FOR UPDATE`) garantem que owner expirado/particionado não
     liquida nem sobrescreve outro owner;
   - constraints/índices para idempotência, expiração de respostas/leaks,
     limites por tenant/período e consultas de snapshot/métricas.
4. **Crypto/segredos:** API deriva/rota chaves do Secret montado (ativo +
   anteriores); ciphertext v2 permanece compatível com AAD `request_id`; nunca
   logar chave/resposta; limite/tamanho/expiração aplicados transacionalmente.
5. **Retenção/purge:** job/transação em lotes pequenos, sem bloquear tráfego;
   `expired_responses`/bytes expostos; retenção 900 s e limite 128 MiB (ou
   revisão aprovada) preservados.

### 3.1 Contrato mínimo da API (a versionar antes de implementar)

- `POST /v1/requests:begin` → `new`/`replay`/`in_progress`/terminal com
  `request_id`, `owner`, `fencing_token`, resposta replay (cifrada em
  trânsito, decriptada na API ou no gateway conforme desenho aprovado).
- `POST /v1/attempts:reserve` (checa exposure caps/limites), `:dispatch`
  (CAS owner/fencing), `:settle` (settled/released/unknown, uso/custo),
  `:release`; respostas idempotentes por `attempt_id`.
- `POST /v1/requests:finish` (resultado, store/expiry), `:delivery`
  (`delivered`/`interrupted`/`replayed`), `:reconcile` (com decisão auditada).
- Coordenação: `reserve_scope` lease/fencing, shared slots/conversations,
  circuit breaker acquire/finish/wait_info.
- `GET /v1/snapshot`/`metrics` redigidos; `GET /v1/lookup`/relatório de
  reconciliação; `POST /v1/maintenance` (purge/checkpoint equivalentes).
- Em indisponibilidade da API: gateway **fail-closed antes do dispatch**
  (503/retryable, `dispatch_occurred=false`); nunca fallback para escrita
  local concorrente nem dispatch sem coordenação. Timeout após dispatch vira
  `outcome_unknown`, sem retry automático.

## 4. Fases de migração e gates

### Fase 0 — pré-requisitos (Infra-resiliência + operador)

- Aprovar capacidade N-1 e PostgreSQL HA/DCS/PgBouncer/pgBackRest/PITR/off-site
  e orçamento; validar storage/rede privada; definir RPO/RTO e janela de
  manutenção; confirmar que `tiger` deixa de ser dependência única.
- **Gate:** nenhuma migração sem capacity plan aprovado, backup/restore drill
  aprovado e rollback documentado.

### Fase 1 — implementação e validação local/staging

**Status 2027-01-02 (implementado localmente, não implantado/migrado):**
`infra/llm-gateway/coordination-api/` contém schema PostgreSQL, serviço
transacional (`CoordinationStore`) com fencing monotônico/leases/idempotência
durável/exposure caps/delivery/reconciliação, `BlobStore` desacoplado
(postgres/filesystem), servidor HTTP autenticado, cliente stdlib e backfill
`migrate_sqlite.py` com reconciliação atômica/rollback; 16 testes de integração
PostgreSQL + HTTP passaram em PostgreSQL 16 local (inclui perda abrupta de
réplica/lease, `outcome_unknown`, concorrência de exposure cap/cap,
replay/postgres/filesystem, falha entre blob/conclusão/entrega, órfãos,
isolamento multi-tenant, reconciliação financeira e backfill SQLite→PG com
rollback). Overlay de staging e gates objetivos em
`apps/staging/thalamus-coordination-api/` e
`THALAMUS-COORDINATION-STAGING-GATES.md` (G0–G6, incluindo ensaio de rollback e
PITR); smoke sintético em `scripts/thalamus-coordination-smoke.py`. Detalhes/limitações em
`THALAMUS-PHASE1-COORDINATION-API.md` e
`THALAMUS-REPLAY-BLOB-STORAGE.md`. Produção permanece no SQLite endurecido;
nenhuma API foi exposta/deployada e nenhum dado foi migrado.

- Implementar schema/migrations + API + cliente no gateway atrás de flag,
  mantendo SQLite como autoritativo por padrão.
- Testes obrigatórios (sem custo de provedor): idempotência concorrente,
  fencing/lease expirado, dois owners, restart de API/DB, falha de escrita,
  replay/expiração/rotação, multi-tenant, circuit breaker, timeout/partição,
  persistência de delivery, reconciliação; carga local com respostas
  extensas/compactação/múltiplos usuários/subagentes.
- **Gate:** suíte verde + revisão de contrato/segurança; flag desligada em
  produção.

### Fase 2 — dual-read/backfill e reconciliação

1. Snapshot consistente do SQLite via backup API (não cópia crua com WAL).
2. Importar para PostgreSQL em transação com contagens/checksums por tabela e
   reconciliação: requests por estado/delivery, attempts/reservas/custo,
   chaves de exposição, afinidade/owners, leases/`outcome_unknown` sem redispatch.
3. Rodar dual-read (gateway compara leitura SQLite vs API shadow) em janela
   controlada, sem escrever na API; divergências zeradas ou explicadas.
4. Congelar escrita no SQLite por tenant/janela curta se necessário; manter
   snapshot somente leitura para reconciliação tardia.

### Fase 3 — cutover Mint (1 perfil primeiro)

- Rollout `maxUnavailable:0` com drenagem graciosa; alternar Mint para API
  autoritativa com dual-write/rollback curto definido; monitorar
  `/readyz`/métricas/alerta, logs, `outcome_unknown`, custo/exposição e
  duplicidade; validar replay/retry real (cliente/harness) sem dispatch novo.
- **Gate:** reconciliação pós-cutover e zero dispatch duplicado em janela
  observada; `storage_up`/API saúde estáveis; rollback testado.

### Fase 4 — cutover Cauê, HA multi-nó e retirada do SQLite

- Repetir com Cauê (Tailscale/tenant/JWT), depois espalhar réplicas entre
  nós com PDB/anti-affinity e testar kill de pod/nó/DB/PgBouncer/partição e
  restore PITR.
- Retirar PVC/SQLite somente após janela de rollback/retenção e evidência de
  que nenhum processo lê/escreve o arquivo; preservar backup conforme
  política.

### Rollback

- Antes de qualquer escrita autoritativa na API: reverter flag e continuar
  no SQLite (snapshot congelado/consistente) sem perda.
- Após início de escritas na API: **não** manter dois escritores; declarar
  janela de manutenção/drain, exportar deltas da API, reconciliar no SQLite
  ou manter API read-only + rollback aprovado; registrar `outcome_unknown` e
  nunca redespachar automaticamente. Rollback só é considerado seguro com
  reconciliação de contagens/exposição e aprovação do operador.

## 5. Critérios de aceitação da migração (objetivos)

1. Reconcilição SQLite→PostgreSQL: 100% das linhas de requests/attempts,
   somas de `reserved_micros`/`actual_micros`, estados e limites conferem
   (diferenças zero ou documentadas/aprovadas).
2. Zero dispatch duplicado em testes concorrentes/retries/corte/failover;
   `outcome_unknown` permanece terminal e explícito.
3. Failover PostgreSQL/PgBouncer dentro do RTO acordado; API/gateway
   fail-closed sem perda de idempotência; PITR restaura backup validado.
4. Replay/expiração/rotação de chave e limites de resposta preservados;
   `expired_responses` purgado em lotes sem bloquear ledger.
5. N-1 comprovada; réplicas Mint/Cauê/API em nós distintos; perda de nó não
   perde estado nem exige intervenção manual para replay.
6. Observabilidade/SLOs continuam cobrindo disponibilidade, latência, erros,
   filas, circuitos, fallback, replay, entrega, SQLite/PG storage e FinOps;
   alertas testados; runbooks/rollback atualizados.

## 6. Coordenação e próximos passos

- **Infra-resiliência:** revisar `THALAMUS-HA-CAPACITY-REQUIREMENTS.md` e
  este plano; entregar proposta de capacidade/HA PostgreSQL/PgBouncer/PITR,
  storage/rede e agenda de drills; confirmar orçamento.
- **Thalamus:** após autorização, iniciar Fase 1 (API/schema/testes) sem
  tocar produção; manter SQLite endurecido e monitorado até cutover aprovado.
  Em paralelo, prototipar o desacoplamento/compressão de respostas grandes e
  testes de contenção sob CPU/IO pressionados, para não repetir o P0 no alvo.
- **Operador:** autorização explícita por fase; nenhuma contratação/migração
  implícita nesta rodada.
