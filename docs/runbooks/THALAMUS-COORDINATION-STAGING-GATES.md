# Thalamus — staging da coordination API e gates de aceitação (Fase 1 ADR-0506)

**Status 2027-01-02:** coordination API PostgreSQL validada localmente/simulada
(16 testes PostgreSQL/HTTP + smoke sintético), overlay de staging preparado em
`apps/staging/thalamus-coordination-api/`. **Produção Mint/Cauê permanecem no
SQLite endurecido; nenhum dado foi migrado, nenhuma API de coordenação foi
implantada em produção e o gateway não foi ligado à API.** Este runbook define
como ensaiar em staging e os gates objetivos para autorizar a futura migração.

Referências: `THALAMUS-POSTGRES-MIGRATION-PLAN.md`,
`THALAMUS-PHASE1-COORDINATION-API.md`, `THALAMUS-REPLAY-BLOB-STORAGE.md`,
`THALAMUS-FINOPS-OBSERVABILITY.md`, ADR-0503/0506/0031.

## 1. O que está pronto para staging

- `infra/llm-gateway/coordination-api/`: schema PostgreSQL, `CoordinationStore`
  transacional, `BlobStore` desacoplado, API HTTP autenticada, cliente stdlib,
  `migrate_sqlite.py` atômico/reconciliado.
- `apps/staging/thalamus-coordination-api/`: PostgreSQL dedicado de staging
  (single-node, 2 GiB), 2 réplicas da API (`maxUnavailable: 0`, PDB), Service,
  ServiceMonitor `/metrics`, PrometheusRule de staging e README de deploy
  manual. **Não está ligado ao ArgoCD nem a `apps/prod`**.
- `scripts/thalamus-coordination-smoke.py`: smoke sintético sem inferência paga
  (auth, readyz, métricas, idempotência/replay, fingerprint/fencing, isolamento
  multi-tenant, cap concorrente, perda abrupta de lease/instância sem dispatch
  duplicado, delivery após falha entre conclusão e entrega, reconcile de blobs).
- Alertas de staging (`apps/staging/thalamus-coordination-api/prometheusrule.yml`):
  `RBXThalamusCoordinationApiDown`, `RBXThalamusCoordinationNotReady`,
  `RBXThalamusCoordinationHttp5xx`, `RBXThalamusCoordinationExpiredReplayBacklog`,
  `RBXThalamusCoordinationBlobStoreHigh`.

## 2. Gates de aceitação (go/no-go)

Nenhum gate pode ser dispensado por conveniência; falha em gate crítico (G0–G4,
G6) bloqueia cutover. Evidências redigidas (sem tokens/ciphertext/prompt) devem
ser anexadas em `backups/` e referenciadas nos PRs de governança.

### G0 — Pré-requisitos de infraestrutura (Infra-resiliência + operador)

- [ ] PostgreSQL HA com DCS/quórum, PgBouncer, PgBackRest/PITR/off-site;
      RPO/RTO acordados e restore PITR ensaiado.
- [ ] Capacidade N-1 e headroom de CPU/IO/disco documentados para Mint/Cauê e
      para PostgreSQL/API (sem repetir a contenção do P0 SQLite de 2027-01-02).
- [ ] Rede privada/endpoint da API, credenciais por serviço/rotação de token e
      `Secret` de staging criados fora do Git.
- [ ] Imagem da coordination API construída/revisada, escaneada e publicada com
      digest imutável; nenhum segredo/ciphertext em logs/imagem.
- [ ] Decisão sobre backend de blobs: PostgreSQL (staging/fallback), filesystem
      (transição single-node) ou object storage S3-compatível privado com
      lifecycle/GC/credenciais/orçamento aprovados.
- [ ] Janela de freeze/drain e backup SQLite consistente verificados.

### G1 — Validação local/CI (sem custo de provedor)

- [ ] `PYTHONPATH=... python3 -B -m unittest discover -s infra/llm-gateway/coordination-api -p 'test_coordination_api.py' -v`:
      16/16 OK contra PostgreSQL 16 descartável.
- [ ] Suíte bridge SQLite (`test_*.py` em desktop-router): 124+ OK, incluindo
      sondas leves e recuperação de finalização adiada/replica abrupta.
- [ ] `bash scripts/test-prometheus-rules.sh`: regras e testes unitários OK.
- [ ] Smoke local contra servidor+PostgreSQL descartável: `ok: true` e 8 checks.
- [ ] `kubectl kustomize apps/staging/thalamus-coordination-api` e kubeconform/
      yamllint no CI sem erros.

### G2 — Staging funcional e observabilidade

- [ ] Aplicar o overlay em `staging`, aguardar 2/2 réplicas Ready e confirmar
      `/readyz` (`ready: true`, `schema_version >= 1`) e `/metrics`.
- [ ] Executar `scripts/thalamus-coordination-smoke.py` via port-forward: saída
      `ok: true`; repetir duas vezes para provar idempotência entre execuções.
- [ ] ServiceMonitor ativo: `up{namespace="staging",service="thalamus-coordination-api"} == 1`
      em ambos os pods; métricas de latência
      (`thalamus_coordination_http_request_duration_seconds_*`), disponibilidade
      (`thalamus_coordination_ready`), exposição
      (`thalamus_coordination_exposure_micros`) e custo monitorado
      (`thalamus_coordination_monitored_cost_micros` e por modelo) visíveis.
- [ ] Alertas de staging disparam em teste controlado e voltam a normalizar;
      nenhum label de métrica contém `request_id` ou segredo.
- [ ] Confirmar `monitored_cost` separado de `billed`/`reconciled`/`paid`
      (ADR-0031); exposição não é orçamento nem cobrança.

### G3 — Falhas, concorrência e isolamento em staging

Executar e anexar resultados (kill de pod/processo, partição, timeout):

- [ ] **Concorrência/fencing:** dois retries concorrentes da mesma chave
      resultam em 1 tentativa e replay/terminal; token antigo é rejeitado 409.
- [ ] **Exposure cap concorrente:** com cap apertado, um reserve vence e o outro
      recebe `exposure_budget_denied`; sem write skew/overspend.
- [ ] **Isolamento multi-tenant:** mesma chave em tenants distintos gera
      `request_id` distinto, ciphertext separado e caps independentes; tenant
      divergente em attempt é rejeitado.
- [ ] **Morte abrupta de réplica/API:** matar um pod durante request ativo;
      lease/instância expira, peer recupera:
      não despachado → `not_executed`/released sem exposição; despachado →
      `outcome_unknown` sem redispatch; owner antigo rejeitado; retry seguro
      conclui no máximo uma vez.
- [ ] **Falha entre blob e conclusão:** rollback não deixa ledger inconsistente;
      `reconcile_blobs` remove arquivo/metadata órfão e marca registro sem blob
      como `completed_no_replay`/`replay_unavailable` (sem nova tentativa ou
      custo).
- [ ] **Falha entre conclusão e entrega:** `delivery_state=not_delivered` é
      observável; replay devolve o mesmo ciphertext sem novo attempt/custo;
      `interrupted→delivered` registra tentativas de entrega corretamente.
- [ ] **Failover PostgreSQL/PgBouncer:** derrubar primário/pooler durante
      escrita; API deve falhar fechada/retornar 503 retryable sem duplicar
      dispatch; após failover, recuperação por fencing continua correta.
- [ ] **Partição/timeout:** cliente perde resposta da API; retry idempotente
      não cria novo dispatch nem custo; `outcome_unknown` é reconciliado apenas
      com evidência (`billed`/`unavailable`/`not_executed`).
- [ ] **PITR/restore:** restaurar backup em instância de staging e validar
      schema, contagens, exposição, blobs e replay; anexar relatório.

### G4 — Backfill e rollback testáveis

- [ ] Fazer cópia congelada do SQLite de staging (ou snapshot de produção
      somente em janela autorizada) e rodar:
      `migrate_sqlite.py --sqlite <copia> --database-url <pg> --blob-backend <...> --report <arquivo>`.
- [ ] Relatório `reconciled: true`, `mismatches: []`, contagens/estados/
      tentativas/exposição/respostas idênticas e hash do SQLite inalterado.
- [ ] Requests `active` bloqueiam o backfill; após drain/freeze, backfill passa.
- [ ] **Falha de reconciliação:** teste/ensaio com divergência injetada prova
      rollback total (target vazio, sem blobs órfãos) e retry limpo.
- [ ] **Rollback de cutover:** antes de escrita autoritativa, reverter flag para
      SQLite; após escrita, não manter dois escritores — congelar/drenar,
      exportar deltas da API, reconciliar no SQLite ou manter API read-only e
      registrar `outcome_unknown` sem redispatch. Ensaio obrigatório em staging
      com evidência de zero dispatch/cobrança duplicada.

### G5 — Shadow/dual-read antes de autoridade

- [ ] Gateway em modo shadow/read-only chama a API sem autoridade; comparar
      respostas/estado/idempotência com SQLite por janela acordada.
- [ ] Divergências: zero não explicadas; toda divergência classificada e
      reconciliada (ADR-0031, sem inventar `billed`).
- [ ] Latência/erros dentro do SLO e sem impacto no caminho de produção SQLite.

### G6 — Cutover gradual (somente após G0–G5 + autorização explícita)

- [ ] Freeze/drain curto; backup SQLite + snapshot PostgreSQL; backfill
      reconciliado (`mismatches: []`); flag de autoridade PostgreSQL;
      `maxUnavailable: 0`; validar replay/expiração/rotação/limites, exposure,
      delivery e zero dispatch duplicado.
- [ ] Mint primeiro; Cauê depois; réplicas/API distribuídas entre nós; testar
      falha de nó/DB/partição e PITR em HA real.
- [ ] Só desativar PVC SQLite após janela de retenção/rollback e evidência de
      reconciliação tardia. Sem autorização explícita, produção permanece em
      SQLite endurecido.

## 3. Observabilidade mínima (staging e futuro cutover)

Métricas Prometheus expostas em `GET /metrics` (sem auth de scrape; sem labels
de request id/tenant/token para evitar cardinalidade e vazamento):

- disponibilidade: `thalamus_coordination_ready`, `up` do ServiceMonitor,
  `/readyz` e `/healthz`;
- latência/erros: `thalamus_coordination_http_requests_total{method,path,status}`
  e histograma `thalamus_coordination_http_request_duration_seconds_*` (path
  normalizado, ex. `/v1/requests/{id}`);
- estados: `thalamus_coordination_requests`, `_attempts`, `_delivery`;
- armazenamento/replay: `_blobs`, `_blob_bytes`, `_expired_responses`,
  `_expired_response_bytes`, resultado de `reconcile_blobs` em logs
  estruturados sem conteúdo sensível;
- financeiro/FinOps (ADR-0031): `_exposure_micros` (compromisso corrente,
  reservado/unknown/settled; não é billed/reconciled/paid) e
  `_monitored_cost_micros` / `_monitored_cost_by_model_micros` (custo
  operacional monitorado liquidado; não é fatura).

## 4. Critérios objetivos de rollback/bloqueio

- Qualquer duplicação de dispatch/cobrança, perda de idempotência, divergência
  de reconciliação não explicada, corrupção/perda de ciphertext, fencing
  aceitando owner antigo, ou failover fora do RTO → **no-go**, congelar cutover
  e voltar ao SQLite endurecido conforme G4.
- Produção só é tocada com autorização explícita do operador e após G0–G5.
