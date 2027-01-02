# Thalamus — Fase 1 ADR-0506: coordination API PostgreSQL, blobs, recovery e gates

**Status:** implementação e validação **local/simulada** + overlay de staging
preparado (2027-01-02); **não implantada em produção, sem migração de dados e
sem alteração do ledger SQLite de produção**. Produção Mint/Cauê permanecem no SQLite endurecido
(revisão `751196f`) até os critérios/gates abaixo e a autorização explícita do
operador + Infra-resiliência.

Referências: ADR-0503, ADR-0506, ADR-0031,
`THALAMUS-POSTGRES-MIGRATION-PLAN.md`, `THALAMUS-COORDINATION-STAGING-GATES.md`,
`THALAMUS-REPLAY-BLOB-STORAGE.md`, `infra/llm-gateway/coordination-api/README.md` e
`rbx-resilience/docs/experiments/2027-01-02-thalamus-ha-requirements.md`.

## 1. Coordination API implementada (Fase 1)

Local: `infra/llm-gateway/coordination-api/`.

- **PostgreSQL schema** (`schema.sql`):
  `request_ledger` (fingerprint, estado, owner, owner_instance, fencing_token,
  lease_expires, response_ref/size/expires, delivery_state/attempts),
  `request_attempts` (reserva, dispatch, settlement_state, actual/reserved
  micros, cost_json JSONB, route/classifier/attempt_index), `exposure_caps`,
  `response_blobs`, `coordination_instances`, `coord_leases`, `circuits`,
  `schema_migrations` e sequence `thalamus_fencing_token_seq`.
- **Idempotência durável:** `request_id = sha256(tenant\0client\0key)`;
  fingerprint divergente => 409 `idempotency_key_conflict`; retries
  concorrentes aguardam (`wait_seconds`) e recebem replay/terminal sem segundo
  dispatch; `outcome_unknown`/`reconciled_*` são terminais.
- **Fencing/leases:** cada claim/reclaim recebe `owner` + `fencing_token`
  monotônico; mutações exigem `(request_id, owner, fencing_token)` com
  `SELECT ... FOR UPDATE`; dispatch exige lease não expirado
  (`idempotency_lease_expired`); réplica/instância morta tem lease expirado
  (`coordination_instances.lease_expires <= now`) e outra réplica recupera:
  - tentativa não despachada → `not_dispatched`/`released`, request
    `not_executed` (retry seguro com nova fencing);
  - tentativa despachada/ambígua → `outcome_unknown`/`unknown`, sem
    redispatch automático;
  - owner/fencing antigos são rejeitados (`request_owner_lost`) após recovery.
- **FinOps/ADR-0031:** reserva/actual micros, settlement_state, exposure caps
  com lock de linha (`SELECT ... FOR UPDATE` evita write skew), delivery
  separado de conclusão, reconciliação `not_executed`/`billed`/`unavailable`;
  replay não cria tentativa nem custo novo; nenhum valor `billed` é inferido
  sem evidência.
- **Replay/blob storage:** ver `THALAMUS-REPLAY-BLOB-STORAGE.md`; a API guarda
  ciphertext opaco via `BlobStore` (`postgres` BYTEA ou `filesystem`
  content-addressed), limites 12 MiB/resposta, 128 MiB total, retenção 900 s,
  purge/expiry e verificação SHA-256; nunca loga conteúdo. Protótipo de
  compressão v3 (gzip antes da cifra, opt-in `THALAMUS_RESPONSE_COMPRESSION=gzip`,
  default off, decripta v2+v3) está implementado/testado no `ResponseVault` do
  gateway, não ativado em produção; `BlobStore` de objetos permanece desenho
  até decisão/provisionamento da Infra.
- **HTTP/API:** servidor stdlib autenticado por bearer token, endpoints de
  heartbeat/begin/attempts/finish/finish_exception/delivery/reconcile/recover/
  purge/exposure_caps/leases/lookup/snapshot/readyz; cliente stdlib.
- **Backfill:** `migrate_sqlite.py` lê SQLite em read-only, recusa requests
  `active` (exige freeze/drain), recusa destino não vazio, copia ciphertext para
  o backend de blobs e faz import + reconciliação numa única transação: qualquer
  divergência de contagens/estados/tentativas/exposição/respostas faz rollback
  total (limpa blobs criados) e permite retry; emite relatório reconciliado.
  O SQLite fonte não é alterado (hash verificado em teste).
- **Consistência/observabilidade da revisão:** `lookup`/`snapshot` usam
  transação `REPEATABLE READ READ ONLY` (gauges mutualmente consistentes);
  blobs filesystem têm chave única por request (evita colisão de expiração/
  exclusão entre tenants/requests) e remoção diferida até commit; reconcile de
  blobs encontra metadados/arquivos órfãos e registros sem blob; delivery só é
  aceito para requests concluídos; tentativa com tenant divergente é rejeitada;
  métricas HTTP normalizam `/v1/requests/{id}` (sem cardinalidade/ID em label);
  loop de manutenção 15 s faz purge/recover/expiração de leases e reconcile de
  blobs a cada 300 s (`THALAMUS_COORDINATION_RECONCILE_INTERVAL_SECONDS`).

## 2. Validação simulada (PostgreSQL 16 local, sem custo de provedor)

Executado com `podman` PostgreSQL 16 + `psycopg 3.3.6` local; **16 testes OK**:

1. idempotência durável, replay, fingerprint conflict, fencing inválido,
   expiração e purge de ciphertext;
2. perda abrupta de réplica/lease com reclaim `not_executed`, novo fencing,
   rejeição do owner antigo e finalização sem dispatch duplicado;
3. crash após dispatch → `outcome_unknown`, exposição reservada preservada,
   owner antigo bloqueado e reconciliação `billed` sem redispatch;
4. concorrência de exposure cap (um `ok`, um `exposure_budget_denied`) e
   retry concorrente aguardando replay com uma única tentativa;
5. replay em backend filesystem (arquivo atômico + purge) e limite de store
   fail-closed `completed_no_replay`;
6. delivery separado (`interrupted`→`delivered`, attempts=2), exposição
   financeira, `finish_exception` sem dispatch → `not_executed`/released,
   leases de coordenação com fencing/expiração;
7. HTTP auth (401 sem token), roundtrip cliente/servidor e snapshot;
8. HTTP concorrente com wait/replay;
9. backfill SQLite→PostgreSQL reconciliado (counts/state/attempts/exposure/
   response bytes/ciphertext preservado) e bloqueio de `active`;
10. dois servidores HTTP = duas réplicas: morte abrupta de uma, recovery da
    peer (`not_executed`), fencing do owner antigo, reclaim seguro, renovação
    de lease e `/metrics` Prometheus (`thalamus_coordination_*`); loop de
    manutenção 15s recupera leases/purga/expira instâncias/leases e reconcilia
    blobs periodicamente;
11. falha entre `put` do blob e commit da conclusão: transação revertida,
    request segue ativo, arquivo órfão é reconciliado e conclusão posterior
    funciona; registro cujo blob desapareceu vira `completed_no_replay` e
    replay retorna `replay_unavailable` sem nova tentativa/custo; metadata
    órfã é removida;
12. remoção filesystem diferida só ocorre após commit (rollback preserva
    arquivo/metadata);
13. isolamento multi-tenant: mesma chave em tenants distintos gera IDs/
    ciphertexts separados, cap de tenant-b não bloqueia tenant-a, tenant
    divergente em attempt é rejeitado, caps concorrentes continuam corretos;
14. falha entre conclusão e entrega: delivery `not_delivered` → `interrupted` →
    `delivered` sem novo attempt ou custo; delivery em request ativo é 409;
15. métricas de latência/HTTP normalizam IDs de request, métricas financeiras
    separam exposição de custo monitorado líquido e delivery só para
    concluídos;
16. backfill com divergência de reconciliação faz rollback total do target e
    limpa blobs criados; retry limpo reconcilia.

Smoke sintético local (`scripts/thalamus-coordination-smoke.py`) contra
PostgreSQL 16 + servidor HTTP descartável: 8 checks OK (auth, readyz, métricas,
idempotência/replay/fencing/delivery, isolamento multi-tenant, cap concorrente,
recuperação de lease/instância sem dispatch duplicado, reconcile de blobs e
métricas financeiras). Overlay de staging em
`apps/staging/thalamus-coordination-api/` validado com `kubectl kustomize` e
`kubectl apply --dry-run=client`; gates completos em
`THALAMUS-COORDINATION-STAGING-GATES.md`.

Validação SQLite de finalização adiada + interrupção abrupta de réplica:
teste `test_abrupt_replica_loss_recovers_deferred_finalization_without_duplicate`
(120+ testes bridge): fila em memória é perdida com a réplica, lease expira,
segunda instância recupera `not_executed`/released sem exposição; owner antigo
não consegue dispatch/reserve; nova tentativa única finaliza uma vez.

## 3. Detecção de degradação e admissão (sondas leves)

No gateway SQLite (produção preservada):

- `probe_storage()` roda em thread daemon separada (padrão 10 s,
  `THALAMUS_STORAGE_PROBE_INTERVAL_SECONDS`) com timeout curto de escrita
  (250 ms, `THALAMUS_STORAGE_PROBE_TIMEOUT_MS`), gravando apenas
  `ledger_probe` — nunca request/prompt/resposta.
- duas falhas consecutivas marcam `thalamus_storage_degraded=1`; admissão falha
  rápido com 503 `local_storage_unavailable` (`dispatch_occurred=false`,
  retryable), sem esperar writer lock nem chamar policy/provedor;
  probe bem-sucedido limpa a degradação.
- `/readyz` expõe `storage_health`; `/metrics` expõe
  `thalamus_storage_probe_ok`, `_degraded`, `_probe_consecutive_failures`,
  `_probe_latency_ms`, `_probe_last_success_age_seconds`; alerta
  `RBXThalamusDesktopStorageDegraded` (critical, 1m) + teste promtool.
- testes: probe falha duas vezes sob writer lock → degraded → request 503
  `local_storage_unavailable` sem dispatch; após liberar lock probe recupera e
  request executa uma vez.

## 4. Migração gradual, rollback e gates de aceitação

Pré-condições (Infra-resiliência + operador): PostgreSQL HA/DCS, PgBouncer,
PgBackRest/PITR/off-site, N-1/CPU headroom, rede/endpoint privado, orçamento
aprovado; API/imagem publicada e revisada (ainda não deployada); credenciais
por serviço; backup SQLite consistente; janela de freeze.

Sequência proposta (checklist objetivo em `THALAMUS-COORDINATION-STAGING-GATES.md`):
1. **Staging/rehearsal:** aplicar overlay `apps/staging/thalamus-coordination-api`
   e schema, rodar suíte PostgreSQL/HTTP + `thalamus-coordination-smoke.py`,
   backfill de cópia SQLite congelada com reconciliação; testar kill de API/
   réplica, failover DB/PgBouncer, timeout/partição, reconcile de blobs e
   restore PITR.
2. **Dual-read/shadow:** gateway chama API apenas em shadow/read-only ou
   compara respostas (sem autoridade); divergências zero/explicadas.
3. **Cutover Mint:** freeze/drain curto, snapshot+backfill reconciliado, flag
   de autoridade PostgreSQL, `maxUnavailable:0`, validação de replay/retry/
   exposição/entrega/zero dispatch duplicado; manter SQLite backup somente
   leitura para reconciliação tardia.
4. **Cauê e HA multi-nó:** repetir, espalhar réplicas/API entre nós, testar
   falhas de nó/DB/partição e PITR; só então desativar PVC SQLite após janela
   de retenção/rollback.

Rollback: antes de qualquer escrita autoritativa na API, reverter flag e manter
SQLite; após escritas, não manter dois escritores — drenar/freezer, exportar
deltas da API, reconciliar no SQLite ou manter API read-only + rollback
aprovado, registrando `outcome_unknown` sem redispatch. Critérios objetivos:
100% reconciliação counts/estado/exposure/respostas; zero dispatch duplicado;
fencing/lease provados em falhas; failover dentro do RTO; PITR validado;
replay/expiração/rotação/limites preservados; SLOs/observabilidade/FinOps
mantidos; rollback testado.

## 5. Coordenação com Infra-resiliência e decisões pendentes

Solicitar à sessão Infra-resiliência (via doc/PR em `rbx-resilience`):
- aprovar topologia PostgreSQL HA/DCS/PgBouncer/pgBackRest/PITR/off-site e
  N-1/CPU headroom; definir RPO/RTO;
- definir backend/endpoint privado de object storage (se adotado para blobs),
  orçamento, credenciais e política de retenção/GC;
- revisar contrato da coordination API/backfill e agenda de drills (kill de
  réplica/API, failover DB/PgBouncer, partição, PITR, rollback);
- manter SQLite endurecido em produção até todos os gates e autorização.
