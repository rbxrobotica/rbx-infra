# Thalamus — SLIs, SLOs e testes de carga simulados (P4)

**Status:** SLIs/SLOs propostos para ratificação do operador/Infra; testes de
carga **simulados locais** executados em 2027-01-02 sem inferência paga ou
tráfego de produção. Nenhum teste de carga foi disparado contra produção.

Referências: ADR-0031 (vocabulário FinOps), ADR-0503/0506 (HA/storage),
`THALAMUS-FINOPS-OBSERVABILITY.md` (métricas/exportador),
`THALAMUS-RESPONSE-RECOVERY.md` (replay/continuidade) e
`THALAMUS-HA-CAPACITY-REQUIREMENTS.md` (gates de HA).

## 1. SLIs e SLOs propostos

Os SLIs abaixo usam apenas sinais já disponíveis (`/readyz`, `/metrics`,
ledger SQLite, exportador read-only e audit logs JSON) e explicitam lacunas
que ainda exigem histograma/coletor contínuo.

| # | SLI | Fórmula/fonte | SLO proposto | Janela | Alerta/ação |
|---|---|---|---|---|---|
| 1 | Disponibilidade do gateway desktop | proporção de scrapes com `thalamus_ready == 1` e `thalamus_storage_up == 1` em Mint/Cauê (`up` do Prometheus + métricas) | ≥99,9% | 30 dias | `RBXThalamusDesktopStorageUnavailable`, `RBXThalamusDesktopScrapeMissing`; rollback/runbook `THALAMUS-LEDGER-STORAGE.md` |
| 2 | Continuidade de entrega | `delivery_states.delivered / (delivered + interrupted)` para respostas concluídas na janela (ledger/exportador; `unknown` histórico 700/45 excluído por ser pré-tracking) | ≥99,5% das entregas rastreadas | 30 dias | `completed_not_delivered`/`delivery_interrupted` no exportador; investigar com `X-Correlation-Id`/`request_id` |
| 3 | Recuperação por replay sem dispatch duplicado | retries idênticos elegíveis que recebem `X-Idempotency-Replayed: true` ou reivindicam `not_executed` com **zero** segundo dispatch; carga local + auditoria `provider_dispatch_recorded`/`request_finished` | 100% zero dispatch duplicado; ≥99% de recuperação quando resposta está armazenada dentro da retenção 900 s | contínuo | qualquer dispatch duplicado = incidente crítico; `RBXThalamusDesktopReplayDisabled` cobre perda de replay/chave |
| 4 | Integridade/expurgo de ciphertext | `thalamus_expired_responses == 0` de forma sustentada após a janela de manutenção (ciclo 30 s) e `thalamus_response_replay_key_present == 1` | 100% dos expirados purgados em ≤2 ciclos (60 s); replay ativo | contínuo | `RBXThalamusDesktopExpiredResponses`, `response_purge_failed`; nunca tornar linha expirada replayable |
| 5 | Desfecho desconhecido | `thalamus_request_states{state="outcome_unknown"}` resolvido por reconciliação; razão de novos `outcome_unknown` sobre requests concluídos | ≤0,5% dos novos requests e nenhum `outcome_unknown` sem triagem >15 min | 30 dias | `RBXThalamusDesktopUnknownOutcome`; reconciliar com evidência do provedor/auditoria, nunca redespachar automaticamente |
| 6 | Capacidade/admissão | respostas `429` locais (`local_admission_queue_full`/tenant/user/deadline) versus `200`; fila máxima e `queue_wait_ms` dos audit logs | <1% de `429` local em operação normal; nenhum 5xx local por saturação | 30 dias | `desktop_ingress`/`inference_response` + `thalamus_coordination_*`; escalar limite/replicas após teste |
| 7 | Latência de admissão/overhead | `queue_wait_ms` e latência total nos audit logs (inclui provedor); futuro histograma Prometheus | p95 de admissão ≤1 s com folga; p95 total acompanha provedor | 30 dias | baseline local abaixo; ainda sem histograma contínuo (lacuna declarada) |
| 8 | FinOps/atribuição | exportador: `monitored_cost_micros` íntegro por tentativa liquidada, campos de faturamento `null` até conciliação | 100% das tentativas liquidadas com custo monitorado disponível; nenhuma promoção indevida a faturado | contínuo | anomalias do exportador + `THALAMUS-FINOPS-OBSERVABILITY.md` |
| 9 | Storage/WAL | `thalamus_storage_database_bytes`, `_wal_bytes`, `_freelist_count`, PVC | DB <800 MiB no PVC 1 GiB; WAL <64 MiB em repouso; sem `disk I/O error` | contínuo | `RBXThalamusDesktopDatabaseLarge`, `RBXThalamusDesktopWALLarge`; hardening P2/ADR-0506 |

Notas:
- `exposure_micros` é exposição corrente (ADR-0031), **não** custo monitorado
  nem faturado; nunca usar como SLI de custo realizado.
- O SLO 1/3/4/5 pode ser avaliado agora com Prometheus + ledger; latência p95
  de admissão e taxa de fila/circuit breaker contínuos exigem expor histogramas
  ou coletar audit logs no Loki (próxima evolução P3/P4).
- `unknown` de delivery (700 Mint / 45 Cauê) é histórico anterior ao
  tracking e não deve poluir o denominador do SLO 2.

## 2. Script de carga simulada

`scripts/thalamus-load-test.py` executa o código real renderizado de Mint/Cauê
em processo, com provedor/política/classificador simulados (sem custo,
credenciais ou rede externa). Mede latência, códigos, replays idempotentes,
dispatches duplicados (deve ser sempre `{}`), snapshot do ledger e storage.

```bash
# Cenário normal (folga de admissão)
python3 -B scripts/thalamus-load-test.py --profile mint --run-id normal-200 \
  --requests 200 --concurrency 16 --duplicate-ratio 0.25 \
  --provider-delay-ms 15 --max-active 16 --max-queue 256 \
  --max-per-tenant 256 --max-per-user 128 \
  --expect-success --expect-no-5xx --json-out /tmp/opencode/mint-normal-200.json

# Cenário de pressão de admissão (limites padrão baixos)
python3 -B scripts/thalamus-load-test.py --profile mint --run-id pressure-100 \
  --requests 100 --concurrency 32 --duplicate-ratio 0.1 \
  --provider-delay-ms 120 --max-active 3 --max-queue 8 \
  --max-per-tenant 8 --max-per-user 4 --admission-deadline 5 \
  --expect-no-5xx --json-out /tmp/opencode/mint-pressure-100.json

# Cauê (mesmo harness, bearer simulado)
python3 -B scripts/thalamus-load-test.py --profile caue --run-id caue-60 \
  --requests 60 --concurrency 8 --duplicate-ratio 0.2 \
  --provider-delay-ms 10 --max-active 8 --max-queue 128 \
  --max-per-tenant 128 --max-per-user 64 \
  --expect-success --expect-no-5xx --json-out /tmp/opencode/caue-normal-60.json
```

## 3. Resultados locais (2027-01-02, sem custo real)

| Cenário | Requisições lógicas / tentativas | Concorrência | Resultado | Latência p50/p95/p99 | Dispatches do provedor | Duplicados |
|---|---|---|---|---|---|---|
| Mint normal | 200 / 250 (25% retry idêntico) | 16 | 250×200; 50 replays; 200 entregues; exposição simulada 1.800 micros | 171/422/645 ms | 200 (1 por lógica) | 0 |
| Mint pressão | 100 / 110 | 32 | 18×200 (17 lógicas + 1 replay), 92×429 locais retryable; 83 `not_executed`; 0×5xx | 21/1170/1318 ms (fila/limites) | 17 | 0 |
| Cauê normal | 60 / 72 (20% retry idêntico) | 8 | 72×200; 12 replays; 60 entregues; exposição simulada 540 micros | 41/146/289 ms | 60 | 0 |
| Mint respostas extensas | 20 / 25 (25% retry idêntico, reply 1 MiB) | 4 | 25×200; 5 replays; 20 entregues; DB 22,2 MiB após 20 ciphertexts; WAL 0 em repouso | 75/495/934 ms | 20 | 0 |
| Cauê multi-tenant/usuários | 120 / 138 (15% retry idêntico, 4 tenants × 8 usuários) | 16 | 138×200; 18 replays; 120 entregues; sem colisão/negação cross-tenant | 110/251/359 ms | 120 | 0 |
| Mint subagentes concorrentes | 160 / 176 (10% retry idêntico, 160 sessões) | 32 | 176×200; 16 replays; 160 entregues; 0×5xx | 270/1467/1878 ms | 160 | 0 |

Interpretação:
- O limite padrão de 3 execuções ativas + fila pequena (tenant 8/usuário 4)
  rejeita excesso com `429` local antes de dispatch, sem 5xx e sem dispatch
  duplicado; o cliente deve respeitar `Retry-After` e reutilizar a mesma chave.
- Em folga, todos os retries idênticos concorrentes receberam replay e cada
  requisição lógica gerou exatamente um dispatch; a exposição simulada por
  request é apenas do harness (não representa tarifa/fatura).
- Respostas extensas: 20 respostas de 1 MiB geraram ~22 MiB de SQLite
  (ciphertext + overhead) e WAL 0 após encerramento/fechamento das conexões;
  o limite 128 MiB de store e 12 MiB por resposta continuam respeitados.
- Multi-tenant/usuários/subagentes: JWTs sintéticos com 4 tenants × 8 usuários
  e 160 sessões únicas concorrentes concluíram sem 5xx, sem dispatch duplicado
  e com entrega integral; filas/limites absorveram a concorrência quando
  configurados com folga (limites padrão continuam conservadores).
- Compactação/tool loops: continuam cobertos pelos testes renderizados
  (payload compactado é nova identidade lógica; retry idêntico do compactado
  é replay; tool loops/subagentes usam escopo/chave próprios).

O harness local não substitui testes em HA/multi-nó nem prova limites de
CPU/rede do cluster; serve de baseline reproduzível e de gate de regressão
para idempotência/admissão, respostas extensas, compactação, multi-tenant e
subagentes concorrentes.

## 4. Próximos passos P4

1. Ratificar SLOs e orçamento de erro com o operador; publicar dashboard
   Grafana com séries `thalamus_*` e alertas do `PrometheusRule`
   `rbx-thalamus-desktop-observability`.
2. Adicionar histogramas/contadores de admissão/fila, latência de dispatch,
   circuit breaker/fallback e `outcome_unknown` (ou pipeline Loki dos audit
   logs) para fechar os SLIs 6/7 e custo por request.
3. Após aprovação/capacidade da Infra-resiliência, repetir os cenários em HA
   com falhas de pod/nó/DB controladas e registrar RTO/RPO reais.
