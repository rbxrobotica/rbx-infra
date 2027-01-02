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
- `records`: cada request com tentativas, modelo, status do provedor,
  `monitored_cost_micros`, `reserved_exposure_micros`, estado de entrega e
  código de razão; sem conteúdo.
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
  `unresolved_requests` e `response_replay` (sem chave/segredo).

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
  processo, reinicia em restart).

O `PrometheusRule` `rbx-thalamus-desktop-observability` (namespace
`llm-gateway`) alerta para storage indisponível, ciphertext expirado não
purgado, DB/WAL grandes, replay/chave desabilitados, `outcome_unknown`
persistente e scrape ausente. Lacuna restante: fila/espera de admissão,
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
