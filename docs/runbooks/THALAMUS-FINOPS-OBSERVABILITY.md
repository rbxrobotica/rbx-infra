# Thalamus — FinOps, custo operacional e observabilidade (P3)

**Status:** terminologia alinhada ao ADR-0031; exportador read-only do ledger
implementado e testado; replay/delivery state ativos em produção desde
2027-01-02. Nenhuma cobrança ou conciliação de fatura é feita por este
runbook.

## 1. Vocabulário canônico (sem somar métricas sobrepostas)

| Termo canônico | Campo / origem no Thalamus | Regra |
|---|---|---|
| `budget_limit` | governança/política fora do ledger | Limite autorizado; **não** inferir de `exposure_limits` |
| `exposure_cap` | `exposure_limits` / `THALAMUS_EXPOSURE_CAP_MICROS` | Teto técnico de exposição reservada, não orçamento autorizado |
| `budget_reservation` / exposição reservada | `request_attempts.reserved_micros` em `reserved`/`unknown` | Capacidade temporária retida; não é custo realizado |
| `observed_usage` | tokens em `request_attempts.cost_json` / audit `attempt_settled` | Utilização observada pelo proxy/gateway |
| `monitored_cost` | `request_attempts.actual_micros` liquidado (`settled`) e tarifa versionada | Custo operacional calculado; **não** é fatura |
| `billed_cost` | ausente no ledger | Sem evidência de fatura/charge final do provedor; exportar `null` |
| `reconciled_cost` / `billing_variance` | ausente no ledger | Exigem conciliação autorizada (rbx-ledger); exportar `null` |
| `paid_amount` | ausente no ledger | Evento financeiro separado; exportar `null` |

- `cost_micros`/`cost_basis` legados não são promovidos silenciosamente a
  `billed_cost`; o exportador novo usa `monitored_cost_micros` apenas quando há
  tentativa liquidada com `actual_micros` inteiro.
- Custos do OpenCode direto permanecem em
  `scripts/export-opencode-client-cost.py` como `client_reported_cost`, nunca
  somados ao custo monitorado do Thalamus.

## 2. Exportador operacional read-only

Script: `scripts/export-thalamus-operational-cost.py` (schema
`rbx.finops.thalamus-operational-ledger.v1`). Abre o SQLite em `mode=ro` e não
exporta prompt, resposta, headers, tokens nem segredos; `request_id` é o hash
unidirecional existente no ledger.

```bash
# 1) Cópia consistente via SQLite backup API dentro do pod (sem parar o gateway)
kubectl -n llm-gateway exec -i deploy/mint-deepseek -c bridge -- python3 - <<'PY'
import sqlite3
s = sqlite3.connect('file:/var/lib/thalamus-affinity/routes.sqlite?mode=ro', uri=True)
d = sqlite3.connect('/var/lib/thalamus-affinity/.export-backup.sqlite')
s.backup(d); d.close(); s.close()
PY
kubectl -n llm-gateway exec deploy/mint-deepseek -c bridge -- \
  cat /var/lib/thalamus-affinity/.export-backup.sqlite > /tmp/opencode/mint-ledger.sqlite
kubectl -n llm-gateway exec deploy/mint-deepseek -c bridge -- \
  rm -f /var/lib/thalamus-affinity/.export-backup.sqlite

# 2) Export JSON (para Cauê use /app/route-affinity equivalente e profile caue)
python3 -B scripts/export-thalamus-operational-cost.py \
  --db /tmp/opencode/mint-ledger.sqlite --compact > /tmp/opencode/thalamus-cost.json
```

O documento contém:

- `summary`: requests por estado e `delivery_state`, custo monitorado,
  exposição reservada, fallbacks/retries, `outcome_unknown`,
  `completed_not_delivered`, e todos os campos de faturamento/concilição
  explicitamente `null`.
- `by_tenant`, `by_tenant_client_model`, `by_tenant_user` e `by_session_task`:
  soma de tentativas/custos por tenant, cliente, usuário (`user_label`),
  modelo, hash de sessão (`session_hash`, sha256 de tenant+escopo lógico, sem
  header/ID bruto) e classe de rota/tarefa (`route_class`,
  `classifier_source`, índice da tentativa) — inclui tentativas
  falhas/fallback. A correlação com uma sessão externa específica continua
  exigindo mapa autorizado separado, pois apenas o hash é persistido.
- `by_tenant_provider_model`: custo monitorado/tentativas por tenant,
  provedor (`deepseek`/`openai`/`mistral`/`unknown`) e modelo, além do
  `provider` em cada tentativa e em `by_tenant_client_model`; atende a quebra
  por provedor sem misturar custo de classificador/execução.
- `exposure_caps`: teto técnico (`exposure_cap_micros`), `used_micros` da
  janela, `utilization_ratio`, `window_start`, período e aviso
  `exposure_cap_not_budget_authorization`; budget autorizado continua `null`
  (`measures.budget_limit_micros`).
- `summary`: inclui `delivery_attempts_total`, estimativa de replay por
  tentativas extras de entrega (`estimated_replay_requests`,
  `estimated_replay_deliveries`,
  `estimated_replay_avoided_monitored_cost_micros`, `estimated_replay_unpriced_requests`)
  e eficiência do classificador (`classifier_attempts`,
  `classifier_monitored_cost_micros`, `classifier_cost_share_of_monitored`,
  `classifier_attempts_by_model`, `execution_attempts_by_classifier_source`,
  `execution_cost_by_classifier_source_micros`).
- `records`: cada request com tentativas, `provider`, modelo, status do
  provedor, `monitored_cost_micros`, `reserved_exposure_micros`, estado de
  entrega, `estimated_replay_attempts`/custo evitado estimado e código de
  razão; cada tentativa inclui `observed_usage` com whitelist de tokens/cache
  (`input_tokens`, `output_tokens`, `cached_input_tokens`,
  `cache_write_tokens`, `total_tokens`, `reasoning_tokens`) e metadados
  `cost_basis`/`monitored_cost_tariff`/`classifier_result`, sem conteúdo;

### 2.1 Benefício econômico de idempotência/replay (estimativa explícita)

O ledger não persiste um contador de replays por chave; `delivery_attempts`
conta escritas de resposta (originais, interrompidas e replays). A estimativa
do exportador é conservadora e documentada:

1. `extra = max(delivery_attempts - 1, 0)` por request concluído;
2. `estimated_replay_deliveries = Σ extra`;
3. `estimated_replay_avoided_monitored_cost_micros = Σ extra × (monitored_cost do
   request, ou exposição reservada não liquidada)`; requests sem preço entram
   em `estimated_replay_unpriced_requests`.

É uma **estimativa operacional de custo monitorado evitado**, não custo
faturado, reconciliado ou pago (ADR-0031), e não inclui cache/latência. Em
2027-01-02 o backup Mint de produção tinha 1047 requests, 1040 tentativas,
335 entregas `delivered`, 1 `interrupted`, 711 `unknown` históricos, custo
monitorado 3.670.808 micros (~USD 3,67) e 1 entrega extra além da primeira;
2 requests com fallback e 3 com retry. O runtime também expõe
`thalamus_replay_served_total` e
`thalamus_replay_estimated_avoided_micros_total`.

### 2.2 Reconciliação com dados dos provedores

Script separado e read-only:
`scripts/reconcile-thalamus-provider-usage.py`, que recebe o JSON do
exportador e um arquivo normalizado `rbx.finops.provider-usage.v1` com
evidências por provedor/janela (`billed_cost_micros`, `paid_amount_micros`,
`invoice_id`, `source`, `evidence_ref`):

```bash
python3 -B scripts/export-thalamus-operational-cost.py   --db /tmp/opencode/mint-ledger.sqlite --compact --output /tmp/opencode/mint-cost.json
python3 -B scripts/reconcile-thalamus-provider-usage.py   --export-file /tmp/opencode/mint-cost.json   --provider-usage-file /tmp/opencode/provider-usage-2027-01.json   --tolerance-ratio 0.01 --output /tmp/opencode/mint-reconciliation.json
```

O resultado (`rbx.finops.thalamus-provider-reconciliation.v1`) aloca o custo
monitorado das tentativas por provedor/janela, compara com a evidência do
provedor (`billing_variance_micros = billed - monitored`), marca cada entrada
como `reconciled`, `variance` ou `missing_provider_evidence`, preenche
`reconciled_cost_micros` apenas dentro da tolerância e mantém `paid_amount`
separado; nunca altera o ledger. Fontes/adaptação investigadas:
- **OpenAI:** API de organização de usage/costs (chave de admin separada) ou
  export de fatura; normalizar por janela UTC e moeda USD.
- **DeepSeek:** export/console de billing/usage por período; sem credencial
  embutida no gateway, ingestão manual/automatizada em arquivo normalizado.
- **Mistral:** console/API de usage/faturas (inclui Public Preview/Standard
  snapshot); conferir moeda/impostos antes de comparar.
- **rbx-ledger:** conciliação financeira autorizada continua sendo a fonte de
  `reconciled_cost`/`paid_amount` de governança; este script produz evidência
  técnica para essa revisão, sem gravar valores no ledger nem em secrets.

### 2.3 Eficiência do classificador

- Frequência/custo: `classifier_attempts` e
  `classifier_monitored_cost_micros` (tentativas `route_class=classifier`) versus
  execução; `classifier_cost_share_of_monitored` mostra o peso no gasto
  monitorado. Em produção 2027-01-02 a afinidade manteve a maioria das
  requisições sem nova classificação; o backup de 1047 requests registrava
  apenas 2 tentativas `mistral-5-nano` (de execuções explícitas sintéticas), e
  a instrumentação de classificação por `route_class` passou a existir no
  ledger; novas amostras devem ser coletadas antes de concluir frequência.
- Cache/latência: o ledger guarda tokens/custo em `cost_json` por tentativa,
  mas não a latência do classificador; frequência e custo vêm do exportador e
  `thalamus_classifier_*`; latência deve ser observada nos audit logs
  (`attempt_settled`/timestamps)/futuro histograma. O classificador usa
  contexto compacto e é chamado apenas em nova seleção/fronteira, não em
  cache de afinidade; qualquer troca para classificação mais frequente ou
  modelo maior deve ser comparada por custo/latência antes de habilitar.
- `anomalies`: custo acima de `--anomaly-threshold-micros` (padrão
  100.000 micros = US$ 0,10 por request), `outcome_unknown`,
  `completed_not_delivered`, `unresolved_exposure` e
  `monitored_cost_unavailable`.

Testes: `python3 -B -m unittest discover -s scripts/tests -p 'test_export_thalamus_operational_cost.py' -v`.

## 3. Distinção entre conclusão e entrega

- `request_ledger.completed_at`/`state=completed*`: provedor concluiu a
  inferência; `response_stored=1` indica resposta cifrada retida (replay).
- `delivery_state`/`delivered_at`/`delivery_attempts`: resposta efetivamente
  escrita ao cliente (ou interrompida). `completed_not_delivered` no exportador
  é a fila de investigação de continuidade, não custo adicional.
- Auditoria: `response_delivery` (`delivered`, `replayed`, `delivery_state`),
  `delivery_interrupted` e `inference_response` sem conteúdo.
- `/readyz` expõe `requests`, `delivery_states`, `exposure_micros`,
  `unresolved_requests` e `response_replay` (sem chave/segredo). `/metrics`
  e `/readyz` usam leituras WAL sem writer lock; falhas de purge/manutenção
  registram `detail` da exceção SQLite (sem conteúdo). 503 por storage/lock
  ocorrem com `dispatch_occurred=false` e não geram custo de provedor;
  finalizações adiadas de requests sem dispatch são resolvidas como
  `not_executed` sem exposição financeira, preservando ADR-0031.

## 3.1 Dashboard Grafana consolidado (P3/P4, 2027-01-02)

Dashboard `Thalamus — Operações, SLOs e FinOps` (UID `thalamus-operational`),
versionado em
`apps/prod/llm-gateway/desktop-router/thalamus-dashboard.json` e provisionado
pelo k8s-sidecar já existente do `kube-prometheus-stack` (ConfigMap gerado
`thalamus-grafana-dashboard` com label `grafana_dashboard=1`; datasource
Prometheus UID `prometheus`). Acesse em
`https://grafana.rbxsystems.ch/d/thalamus-operational`.

Cobertura dos painéis:
- **Visão geral/SLOs:** `thalamus_ready` em 24h (alerta/indicador SLO 99,9%;
  retenção Prometheus atual é 7d, então 30d exige armazenamento/gravação
  histórica futura), continuidade de entrega pelo ledger
  `delivered/(delivered+interrupted)` (SLO 99,5%), concluídas vs entregues,
  interrupções de entrega, replays servidos, custo monitorado evitado por
  replay (estimativa), exposição atual, custo monitorado acumulado, razão de
  erro 1h, slots ativos, fila e circuitos abertos.
- **Tráfego/latência/erros/continuidade:** taxa por outcome, erros por
  reason/source, p50/p95/p99 da latência mediada (histograma de sucesso),
  taxa de inferência concluída vs resposta entregue/interrompida, replay/s e
  bytes/s, custo evitado/s estimado.
- **Admissão/filas/circuitos:** slots/fila/capacidade por pod, rejeições por
  motivo, espera máxima/média, estado open/half-open/falhas e retry_after por
  modelo, fallback e tentativas por modelo/estado.
- **Replay/entrega/SQLite:** `delivery_states` (diferencia inferência
  concluída de entrega), estados do ledger, ciphertext expirado, replay
  habilitado/chave, banco/WAL/freelist/páginas, storage_up, WAL e expirados.
- **FinOps/classificador/limites:** exposição vs custo monitorado (ADR-0031,
  sem confundir com faturado), custo monitorado por modelo, utilização do
  exposure cap técnico, tentativas/custo monitorado do classificador por
  modelo, origem da classificação (`mistral`/`luna`/`rules`) e ready/draining
  por pod.

O dashboard usa apenas séries Prometheus agregadas e redigidas. A quebra por
tenant/usuário/sessão/tarefa permanece no exportador read-only JSON
(`scripts/export-thalamus-operational-cost.py`) para evitar alta
cardinalidade/identificadores no Prometheus.

## 4. Correlação e alertas operacionais

Cadeia de correlação sem conteúdo: `X-Correlation-Id` (ou gerado) →
`desktop_ingress` / `conversation_scope` (`scope_hash`) →
`idempotency_admitted` (`request_id`) → `provider_dispatch_recorded`
(`attempt_id`/`route_id`) → `attempt_settled` → `request_finished` →
`response_delivery`/`inference_response`.

Alertas Kubernetes já existentes (`RBXThalamus*`, `RBXDesktopGateway*`,
`RBXNode*`) e, desde 2027-01-02, o endpoint `/metrics` dos gateways desktop
(Mint `:18192` no listener desktop; Cauê `:4000` no listener de callback,
necessário porque o front Cauê é loopback-only para Tailscale). O endpoint
expõe somente gauges agregados do ledger/armazenamento/coordenação, sem
prompt/resposta/token/segredo; o scrape do Prometheus usa as anotações
`prometheus.io/scrape` (job `kubernetes-pods-annotations`) e o NetworkPolicy
`mint-deepseek` permite ingress do namespace `monitoring` na porta 18192.

Métricas principais (`thalamus_*`):
- `thalamus_ready`, `thalamus_draining`, `thalamus_storage_up`;
- `thalamus_request_states{state}`, `thalamus_attempt_states{settlement_state}`,
  `thalamus_delivery_states{delivery_state}`, `thalamus_unresolved_requests`;
- `thalamus_expired_responses`, `thalamus_expired_response_ciphertext_bytes`;
- `thalamus_exposure_micros` (exposição corrente ADR-0031; não é custo
  monitorado nem faturado);
- `thalamus_response_replay_enabled`, `_key_present`, `_retention_seconds`,
  `thalamus_response_store_limit_bytes`;
- `thalamus_storage_database_bytes`, `_wal_bytes`, `_page_size`,
  `_page_count`, `_freelist_count`, `_auto_vacuum`;
- `thalamus_coordination_active_slots`, `_expired_slots`,
  `_active_conversations`, `_expired_conversations`.

Métricas operacionais adicionadas em 2027-01-02 (`lifecycle.RuntimeMetrics` e
snapshot do ledger/circuitos):
- admissão/fila: `thalamus_admission_active`, `_queued`, `_capacity`,
  `_max_queue`, `thalamus_admission_admitted_total`, `_completed_total`,
  `thalamus_admission_rejected_total{reason}`, `_wait_seconds_total`,
  `_wait_seconds_max`, `_max_active_observed`, `_max_queued_observed`;
- respostas/latência: `thalamus_responses_total{outcome,status}`,
  `thalamus_inference_completed_total` (inferência concluída pelo provedor),
  `thalamus_response_delivery_total{delivered,replayed}` (entrega/interrupção
  ao cliente), `thalamus_request_errors_total{status,reason,source,phase,dispatch}`,
  histograma `thalamus_request_duration_seconds{outcome}`;
- roteamento/circuito: `thalamus_circuit_open{model}`, `_half_open`,
  `_failures`, `_retry_after_seconds`, `thalamus_attempts_by_model`,
  `thalamus_fallback_requests`, `thalamus_execution_classifier_sources`;
- FinOps/classificador: `thalamus_monitored_cost_micros`,
  `thalamus_monitored_cost_by_model_micros`,
  `thalamus_classifier_attempts{model}`,
  `thalamus_classifier_monitored_cost_micros{model}`,
  `thalamus_exposure_cap_micros{scope,period}`, `_used_micros`,
  `_utilization_ratio`;
- replay: `thalamus_replay_served_total`, `_served_bytes_total`,
  `thalamus_replay_estimated_avoided_micros_total` (estimativa de custo
  monitorado evitado por replay, não é custo faturado; contador local do
  processo, reinicia em restart);
- coordination API PostgreSQL (staging/local; não produção): métricas
  `thalamus_coordination_ready`, `_requests`, `_attempts`, `_delivery`,
  `_exposure_micros` (exposição corrente ADR-0031; não é billed/reconciled/
  paid), `_monitored_cost_micros` e `_monitored_cost_by_model_micros` (custo
  operacional monitorado liquidado; não é fatura), `_blobs`/`_blob_bytes`,
  `_expired_responses`/`_expired_response_bytes`, e HTTP
  `thalamus_coordination_http_requests_total`/`_request_duration_seconds_*`
  com path normalizado. Alertas de staging em
  `apps/staging/thalamus-coordination-api/prometheusrule.yml`; gates em
  `THALAMUS-COORDINATION-STAGING-GATES.md`.
- sonda leve de storage/admissão: `thalamus_storage_probe_ok`,
  `thalamus_storage_degraded`, `_probe_consecutive_failures`,
  `_probe_latency_ms`, `_probe_last_success_age_seconds` (probe de escrita
  250 ms/10 s; 2 falhas → degraded → admissão 503
  `local_storage_unavailable` sem dispatch); alerta
  `RBXThalamusDesktopStorageDegraded`.

O `PrometheusRule` `rbx-thalamus-desktop-observability` (namespace
`llm-gateway`) alerta para storage indisponível, ciphertext expirado não
purgado, DB/WAL grandes, replay/chave desabilitados, `outcome_unknown`
persistente, scrape ausente, pressão de admissão, rejeições locais, razão de
erro >5%, circuito aberto e entrega interrompida. Em 2027-01-02 todos os
grupos `rbx.thalamus.desktop.*` foram carregados no Prometheus com
`health=ok`, `lastError=None` e estado `inactive` (sem falso disparo), com os 3
targets Mint/Cauê `up`; os 27 alertas Thalamus/desktop também passaram
`promtool check rules` (12 desktop + 15 observability) via
`scripts/test-prometheus-rules.sh`/`extract-thalamus-prometheus-rules.py` no
CI. O dashboard foi carregado no Grafana com 43 painéis e as 58 consultas
PromQL foram validadas na API Prometheus; a validação de firing sintético/unit
tests deve ser mantida junto às mudanças de regra. Lacuna restante: fila/espera de admissão,
latência/circuit breaker/fallback e custo monitorado rateado por request só
estão nos eventos JSON de auditoria/exporter read-only; não inferir
custo/falha de entrega apenas de `kube_pod_status_ready`.

## 5. Limites e governança

- `budget_limit`, `budget_available`, `quota` e `rate_limit` continuam
  autorizados pela governança/política; o ledger só aplica `exposure_cap`.
- Conciliação com fatura do provedor é responsabilidade do `rbx-ledger` conforme
  ADR-0031; este exportador não altera estados do ledger.
- Anomalias de custo não disparam retry/fallback automático nem trocam modelo;
  exigem revisão humana ou política aprovada.
