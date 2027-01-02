# Thalamus — requisitos de disponibilidade, HA e capacidade (P2)

**Status:** requisitos definidos pelo Thalamus para coordenação com a sessão
**Infra-resiliência**; **não** é autorização de compra, mudança de nós ou
orçamento. Infra-resiliência é responsável pela infraestrutura compartilhada
(nós, PostgreSQL HA, PgBouncer, PITR/backups, storage, rede privada); Thalamus
define e valida seus gates de disponibilidade/capacidade.

Referências: ADR-0503 (coordenação compartilhada), ADR-0012/0010,
`THALAMUS-SHARED-COORDINATION-ASSESSMENT.md`,
`THALAMUS-INFRA-EXPANSION-COMPARISON-2026-12-31.md`,
`PGBACKREST-BACKUP.md`, `PGBOUNCER-GOVERNED-POOLING.md`.

## 1. Estado atual observado (2027-01-02)

- Nós de aplicação: `tiger` 4 vCPU/8 GiB (CPU 34%, memória 78%; alloc
  requests 98% CPU/91% memória), `altaica` 4/8 (47% CPU/86% memória; alloc
  99%); `sumatrae` control-plane 4/8 (87% CPU; memória >100% reportada);
  `bengal` 4/8 livre mas taint `rbx.io/os-pilot=ubuntu-2604:NoSchedule`
  (apenas alvo descartável/ADR-0010); `jaguar` 8/24 dedicado a
  PostgreSQL/analytics. **Não há N-1 comprovada.**
- Workloads Thalamus: `mint-deepseek` 2 réplicas em `tiger` (PVC RWO
  `local-path`, requests 2×15m CPU/32Mi; rolling `maxUnavailable:0`),
  `thalamus-caue` 1 réplica `Recreate` (gateway 50m/64Mi + tailscale
  50m/64Mi), `mint-policy` 1 réplica (30m/64Mi), `caue-policy` 1 réplica
  (50m/64Mi), `thalamus-server` 1 réplica (100m/128Mi) em `altaica`.
- Coordenação/ledger/afinidade/respostas cifradas estão em SQLite no PVC
  `local-path` preso a `tiger`; perda do nó/volume perde estado e leases.
  PostgreSQL é host único `jaguar`; pgBackRest/PITR e PgBouncer ainda são
  gates da Infra-resiliência.
- Replay cifrado ativo (900 s, 128 MiB) desde 2027-01-02; entrega
  (`delivered_at`/`delivery_state`) e `scope_hash` auditáveis.

**Atualização de prioridade (2027-01-02 ~18:17 UTC):** a recorrência de
contenção de lock SQLite sob saturação de CPU/IO do `tiger` (segundo P0 de
persistência no dia; `THALAMUS-LEDGER-STORAGE.md` §1.1) reforça que N-1/CPU
headroom, storage compartilhado transacional e desacoplamento de respostas
grandes são necessários; recomenda-se priorizar a revisão de capacidade e os
gates da migração PostgreSQL HA, sem migração emergencial sem pré-requisitos.

**Artefatos Fase 1 para revisão (2027-01-02):** a coordination API PostgreSQL
com fencing/leases/idempotência durável, o backfill SQLite→PG reconciliado e a
avaliação de blob storage desacoplado/compressão/objeto estão em
`infra/llm-gateway/coordination-api/`,
`THALAMUS-PHASE1-COORDINATION-API.md`, `THALAMUS-REPLAY-BLOB-STORAGE.md` e o
overlay de staging `apps/staging/thalamus-coordination-api/` (gates em
`THALAMUS-COORDINATION-STAGING-GATES.md`); pendem da Infra-resiliência os recursos HA PostgreSQL/PgBouncer/PgBackRest/PITR,
rede/endpoint privado para eventual object store e capacidade N-1.

## 2. Requisitos de disponibilidade do Thalamus

| Componente | Requisito P2 | Estado atual / lacuna |
|---|---|---|
| Entrada privada desktop | ≥2 caminhos saudáveis independentes do pod (Service/ingress privado estável; sem túnel preso a um pod); troca de transporte sem perder requisição em voo (replay cobre resposta concluída) | SSH/túnel local; Cauê via Tailscale sidecar; falta entrada privada redundante |
| Mint bridge | ≥2 réplicas em nós distintos, `maxUnavailable:0/maxSurge:1`, PDB `minAvailable:1`, readiness barata (TCP/HTTP), drain gracioso; perda de 1 nó mantém ≥1 réplica | 2 réplicas no mesmo `tiger`/PVC RWO; PDB existe mas não protege nó |
| Cauê bridge | ≥2 réplicas (ou failover explícito) em nós distintos, `RollingUpdate`/PDB, Tailscale com identidade/HA validada; `Recreate` deixa de ser janela obrigatória | 1 réplica `Recreate`; sidecar Tailscale acoplado |
| Policies Mint/Cauê | ≥2 réplicas cada, anti-affinity/topology spread, PDB `minAvailable:1`, probes 5s/10s (já corrigidas), rollout sem queda de endpoint | 1 réplica cada; alerta `RBXThalamusPolicyNotReady` cobre failover |
| Thalamus server | 2 réplicas em nós distintos, PDB, DB HA + PgBouncer | 1 réplica em `altaica` |
| Estado compartilhado | Coordenação transacional com fencing/leases entre nós (PostgreSQL HA via PgBouncer ou serviço de coordenação dedicado, conforme ADR-0503); sem SQLite `local-path` em caminho multi-nó | SQLite `local-path` no `tiger`; requer migração/dual-read/backfill e testes de partição |
| PostgreSQL/PITR | HA gerenciado/piloto Patroni+etcd ou equivalente; PgBouncer em par; pgBackRest/WAL/off-site e drills R1–R3 aprovados; RPO/RTO acordados com Infra | host único `jaguar`; pgBackRest/PITR e PgBouncer são gates pendentes da Infra |
| Observabilidade | Exporter/coletor para filas, leases, circuit/retry/disconnect, `outcome_unknown`, custo monitorado e entrega; alertas acionáveis | Desde 2027-01-02 `/metrics` Prometheus + PrometheusRule `rbx-thalamus-desktop-observability` cobrem ledger/storage/replay/coordenação; fila/latência/circuit breaker contínuos e custo por request ainda dependem de histogramas/coletor (ver `THALAMUS-SLIS-SLO-LOAD.md`) |

### Metas propostas (a ratificar com operador/Infra)
- **Disponibilidade governada mensal:** 99,9% após P2 (excluindo manutenção
  anunciada); falha de 1 pod/nó não deve deixar policy/gateway sem endpoint.
- **Continuidade de resposta:** desconexão de cliente com resposta concluída
  recuperável em ≤15 min via replay, com **zero** dispatch duplicado; falha de
  gateway após resposta armazenada mantém replay (mesmo PVC/estado
  compartilhado).
- **RPO de estado/ledger:** ≤5 min para dados financeiros/auditoria após
  PostgreSQL HA + PITR/backups aprovados; **RTO** de coordenação/DB ≤30 min em
  failover testado. SQLite single-node atual não atende RPO/RTO de HA.
- **Capacidade N-1:** após reservas de sistema/`kube-reserved` em cada worker,
  os nós sobreviventes devem comportar requests atuais + HA Thalamus +
  crescimento acordado; `bengal`/`jaguar` não contam como pool de produção.

## 3. Requisitos de capacidade (para a sessão Infra-resiliência)

- **Pool de apps:** recomenda-se **2 workers 8 vCPU/16 GiB+** (baseline
  econômico Core VPS 8 8/24 estimado em ~€25,40/mês sem VAT; Performance Plus
  8 ~€56/mês) em domínios de falha adequados, com inventário/taints e
  `kube-reserved/system-reserved` ativados após folga; ver comparação
  técnico-econômica. Sem isso, não espalhar réplicas/declarar N-1.
- **Thalamus HA requests adicionais aproximados:** policies +1 réplica cada
  (+80m CPU/+128Mi), server +1 (+100m/+128Mi), Cauê +1 réplica (+100m/+128Mi);
  total aproximado do Thalamus em HA ~0,6 CPU/0,9 GiB de requests, mais
  headroom para surge/drain e crescimento; PgBouncer/coordination
  API/exporters ~1,2 CPU/2 GiB conforme avaliação de expansão.
- **PostgreSQL HA/DCS/backup:** 3 nós de banco + DCS etcd dedicado (ou
  equivalente gerenciado) e off-site aprovados separadamente pela Infra; não
  contar DB nodes no N-1 dos apps; validar preços/fatura/VAT/câmbio antes de
  contratar. `jaguar` permanece host único até migração/failover validados.
- **Rede privada:** entrada redundante/Service-backed para Mint/Cauê, com
  health checks e troca de rota observável; sem túnel substituído durante
  trabalho ativo; logs de probe/transporte/correlação.

## 4. Testes controlados de aceitação (gate P2)

Executar somente após capacidade/HA da Infra aprovados; cada teste deve ter
evidência redigida, horário/correlação e rollback:

1. **Pod kill/falha de container** de Mint, Cauê, policy e server: endpoints
   mantêm ≥1 Ready; nenhum 503/429 local não explicado; leases expiram por TTL
   e são recuperados sem lock órfão; requisições concluídas em replay
   continuam recuperáveis por 15 min.
2. **Drain/rollout de nó** (`cordon/drain` de 1 worker por vez): Mint sem
   indisponibilidade (`maxUnavailable:0`), Cauê/policies com PDB respeitado,
   `drain` termina dentro do grace; estado compartilhado não fica preso.
3. **Failover PostgreSQL/PgBouncer** com réplicas em nós distintos: policy e
   server continuam prontos dentro do RTO; conexões limitadas por PgBouncer;
   reconexão/backoff sem crash loop; auditoria/ledger íntegros.
4. **Partição/atraso de rede entre gateway e coordenação:** fencing rejeita
   owner expirado, não há dispatch duplicado; `outcome_unknown` permanece
   explícito; readiness retorna 503 em vez de admitir sem storage.
5. **Restart de gateway após resposta concluída:** retry com mesma identidade
   devolve replay idêntico sem dispatch novo; expiração/corrupção retornam 409
   terminal sem redispatch.
6. **Compactação/retry de clientes reais** (Codex/OpenCode) durante concorrência
   multi-tenant: sem colisão de escopos pai/filho, filas dentro dos limites,
   fair FIFO local, zero duplicatas; validar `scope_hash`/correlation.

## 4.1 Capacidade simulada local (2027-01-02)

Testes gratuitos com o gateway renderizado e provider/policy simulados
(`scripts/thalamus-load-test.py`; sem tráfego/custo de produção):

- Mint normal: 200 lógicas / 250 tentativas, concorrência 16, provedor
  simulado 15 ms → 250×200, 50 replays idempotentes, 0 dispatch duplicado,
  p50/p95/p99 171/422/645 ms, banco 450 KiB, WAL 0 em repouso.
- Mint pressão (3 ativas, fila 8, tenant 8/usuário 4, provedor 120 ms):
  100 lógicas / 110 tentativas, concorrência 32 → 17 dispatches únicos,
  18×200 (17 + 1 replay), 92×429 locais retryable, 0×5xx, 0 duplicado.
- Cauê normal: 60 lógicas / 72 tentativas, concorrência 8 → 72×200, 12
  replays, 0 duplicado, p50/p95/p99 41/146/289 ms.

Extensões 2027-01-02 (mesmo harness, sem custo):
- Mint respostas extensas 1 MiB: 20 lógicas/25 tentativas, concorrência 4 →
  25×200, 5 replays, 0 duplicado, DB ~22,2 MiB, WAL 0 em repouso.
- Cauê multi-tenant/usuários: 120 lógicas/138 tentativas, 4 tenants × 8
  usuários, concorrência 16 → 138×200, 18 replays, 0 duplicado/5xx.
- Mint subagentes/sessões concorrentes: 160 lógicas/176 tentativas, 32
  concorrência → 176×200, 16 replays, 0 duplicado/5xx.

Esses números são baseline local de admissão/idempotência/capacidade; não
substituem testes em HA/multi-nó nem medem limites de CPU/rede de
`tiger`/`altaica`. Migração PostgreSQL HA e fases/gates estão em
`THALAMUS-POSTGRES-MIGRATION-PLAN.md`; SLIs/SLOs propostos e lacunas de
instrumentação em `THALAMUS-SLIS-SLO-LOAD.md`.

## 5. Fronteira de coordenação e pendências

- **Infra-resiliência:** contratação/ingresso de nós, reservas, PostgreSQL
  HA/DCS, PgBouncer, pgBackRest/WAL/off-site/drills, storage/rede e
  exporters/coleta.
- **Thalamus:** requisitos acima, migração de coordenação/ledger com
  dual-read/backfill/fencing, PDB/anti-affinity dos próprios workloads,
  rollout/rollback, testes de aplicação e critérios de aceitação.
- **Pendências atuais:** N-1 não comprovada; policies/Cauê/server single
  replica; SQLite local-path no `tiger`; PostgreSQL/PITR/PgBouncer sob
  responsabilidade da Infra; replay ativo coberto por testes, mas HA de
  storage/coordenação ainda necessária para perda de nó.
