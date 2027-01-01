# Thalamus — comparação técnico-econômica de expansão (2026-12-31)

**Status:** preparação e orçamento estimado; **nenhuma compra, contratação,
migração ou alteração de produção foi executada**. Preços são snapshot público
de 2026-12-31, excluem impostos/variação cambial e devem ser confirmados na
fatura/contrato antes de autorizar. Alternativa recomendada em fases; não é
autorização de gasto.

## 1. Premissas e fontes

- Capacidade medida em 2026-12-31: `tiger` + `altaica` = 2 × (4 vCPU/8 GiB),
  requests ~7,93 CPU/15,14 GiB; N-1 inexistente. `jaguar` 8 vCPU/24 GiB
  dedicado a PostgreSQL/analytics; `sumatrae` 4 vCPU/8 GiB control-plane em
  manutenção/94% memória; `bengal` 4 vCPU/8 GiB livre mas taint
  `rbx.io/os-pilot=ubuntu-2604:NoSchedule` (ADR-0010); demais hosts em papéis
  DNS/mail/workbench (4 GiB ou fora do cluster).
- Incremento HA dos apps: ~1,2 CPU/2,0 GiB (2 PgBouncer, 2 coordination API,
  exporters/backup); reservas `kube-reserved=500m/2Gi` +
  `system-reserved=250m/512Mi` = 750m/2,5 GiB por worker; crescimento RBX
  inicial de 30% (~2,4 CPU/4,5 GiB).
- Fórmula N-1 do app pool: capacidade dos sobreviventes menos reservas >=
  requests atuais + HA + crescimento; `jaguar` e `bengal` taintado não contam.
- Preços Contabo consultados em 2026-12-31 (`contabo.com/en/vps`,
  `/en/vps-performance`, `/en/auto-backup`), EUR/mês **excluindo VAT**, na
  modalidade exibida de 24 meses (promoção inicial; revalidar preço após o
  período); tráfego ilimitado com fair use; NVMe incluso nos planos Plus.
  Não há plano público exato de 8 vCPU/16 GiB; o Core VPS 8 e o Performance
  Plus 8 oferecem 8 vCPU/24 GiB (mais memória, mesmo atendendo/excedendo
  8/16). Câmbio ilustrativo de 2026-12-31: EUR 1 = USD 1,0585
  (https://api.frankfurter.dev/v1/latest?base=EUR&to=USD).
- Off-site: `RSYNC-NET-READINESS.md` (consulta oficial de 2026-10-12):
  Standard mínimo 800 GB a **USD 12/mês** (ou USD 0,015/GB-mês), snapshot
  ZFS 7 dias; technical rclone 200 GB a USD 24/ano (não escolher como baseline
  combinado). Revalidar preço/contrato antes de comprar.
- Operação: horas internas não têm taxa horária registrada; a tabela usa
  horas/mês separadas e uma sensibilidade ilustrativa de €50/h, a substituir
  pela taxa real. Contabo Auto Backup aparece incluído nos planos no snapshot,
  mas não substitui pgBackRest/PITR; confirmar na fatura.

## 2. Alternativas

| Alternativa | Capacidade / N-1 | Custo incremental mensal (infra, sem VAT) | Avaliação técnica |
|---|---|---:|---|
| **A. Reaproveitar máquinas RBX** | Só `bengal` está livre (4/8) e taintado; somado ao pool atual (12 CPU/24 GiB) dá N-1 de 8 CPU/16 GiB e folga ~0,04 CPU/0,76 GiB após requests + pods de sistema (~30m/96Mi), insuficiente para HA e crescimento. `sumatrae` está em manutenção/94% memória; `jaguar` é dedicado a PostgreSQL/analytics; DNS/mail/workbench têm 4 GiB ou outra finalidade. | €0 de VPS novo (custo já afundado); risco/ops e possível indisponibilidade não quantificados | **Não fecha N-1 nem HA.** `bengal` permanece apenas alvo descartável de restore/PITR e canário stateless tolerado (ADR-0010); remover taint exigiria piloto 30/90d + controle de frota + gate, e ainda não dispensa os dois workers 8/16 para reservas+crescimento. Rejeitada como expansão principal. |
| **B1. 2 workers 8 CPU/16 GiB (Core VPS 8 equivalente 8/24, 150 GB NVMe)** | Pool 4 nós (2×4/8 atuais + 2×8/24): 24 CPU/64 GiB; perde 1 nó 8/24 → N-1 bruto 16/40; após reservas em 3 sobreviventes (2,25/7,5 GiB) utilizável 13,75/32,5; atual+HA 9,13/17,14; sobra 4,62/15,36; com crescimento 30% (~2,4/4,5) resta ~2,2 CPU/10,86 GiB. | 2 × €12,70 = **€25,40 ≈ USD 26,89/mês** | Atende N-1 de apps com boa margem (o plano tem 24 GiB, mais que 16); custo agressivo, CPU compartilhada/plano promo 24m. Adequado para workers de apps e PgBouncer/coordination API. |
| **B2. 2 workers 8 CPU/16 GiB (Performance VPS Plus 8 equivalente 8/24, 450 GB NVMe, AMD EPYC)** | Mesma capacidade/N-1 de B1 (24 CPU/64 GiB; N-1 utilizável 13,75/32,5 GiB). | 2 × €28,00 = **€56,00 ≈ USD 59,28/mês** | Mais desempenho/IO previsível e NVMe maior; ~€30,60/mês acima de B1. Opção se CPU sustentada/IO for requisito comprovado. |
| **C1. PostgreSQL HA dedicado (3 × Performance VPS Plus 4, 4/8/150 GB NVMe) + DCS etcd dedicado (3 × Core VPS 4, 4/8/100 GB SSD)** | 3 DB nodes em domínios de falha + quórum DCS 3 (separado do etcd k3s); não conta como N-1 de apps. Capacidade recomendada para footprint atual ~1,7 GiB DB/~2 GiB RSS e crescimento. | 3×€10,80 + 3×€5,76 = **€49,68 ≈ USD 52,59/mês** | Atende gate de HA/PITR com NVMe e baixa latência; 8 GiB por DB node é o mínimo, medir margem/16 GiB antes de comprar. Preferível a colocar DB no pool de apps. |
| **C2. C1 com DB nodes 6/12 GB NVMe (Performance Plus 6)** | Margem extra de memória; DCS igual C1. | 3×€15,20 + €17,28 = **€62,88 ≈ USD 66,56/mês** | Se medição/growth exigir >8 GiB por DB node; +€13,20 vs C1. |
| **C3. Reusar `jaguar` como 1 DB node** | Exigiria evacuar/migrar analytics e bancos compartilhados para HA; risco de co-locação/isolação e indisponibilidade. | Economia potencial de 1×€10,80 = €10,80/mês frente a C1 | **Não recomendado no primeiro corte**: `jaguar` é host único atual de todos os bancos; tratá-lo como um dos 3 nós exige reprovisionamento/isolamento e migração coordenada. Avaliar depois, com gate próprio. |

## 3. Pacote recomendado e custo total mensal

**Pacote conservador (apps em Core VPS 8 + PostgreSQL HA em Performance Plus 4 + DCS dedicado + off-site):**

| Item | Custo mensal (excl. VAT) |
|---|---:|
| 2 workers apps (Core VPS 8: 8 vCPU/24 GiB/150 GB NVMe) | €25,40 (≈ USD 26,89) |
| 3 nós PostgreSQL HA (Performance VPS Plus 4: 4 vCPU/8 GiB/150 GB NVMe) | €32,40 (≈ USD 34,29) |
| 3 membros DCS etcd dedicado (Core VPS 4: 4 vCPU/8 GiB/100 GB SSD) | €17,28 (≈ USD 18,29) |
| Off-site `rsync.net` Standard mínimo 800 GB (Zurique) | USD 12,00 (≈ €11,34) |
| **Subtotal infraestrutura** | **€86,42 ≈ USD 91,47/mês** |
| Operação recorrente (estimativa; validar): 4–8 h/mês a €50/h ilustrativo | €200–400/mês (≈ USD 212–423) |
| **Total recorrente ilustrativo (infra + ops)** | **€286–486/mês ≈ USD 303–514/mês** |

- Variante com workers Performance Plus 8: infraestrutura **€117,02 ≈
  USD 123,86/mês** (subtotal antes de ops; +€30,60/mês vs Core).
- Variante só apps (B1) sem HA de banco: €25,40/mês + eventual off-site USD 12
  para o backup do jaguar atual; não resolve HA do PostgreSQL.
- **Armazenamento:** incluído nos VPS (150 GB NVMe por DB node/worker; 100 GB
  SSD por DCS). O banco atual soma ~1,7 GiB; 3 fulls comprimidos + 2 semanas
  de WAL devem caber com folga em 150 GB, a confirmar após medição de retenção.
  Não orçar volume extra sem medição; `jaguar` tem ~330–394 GiB livres hoje.
- **Rede:** tráfego ilimitado/fair use incluído nos planos Contabo; WAL/backup
  incremental e restore completo usam porta de 150–600 Mbit/s/1 Gbit/s
  conforme plano. Confirmar limite de fair use e egress do `rsync.net` no
  contrato; não orçar transferência extra sem medição.
- **Backup/continuidade:** `rsync.net` Standard USD 12/mês é o baseline
  orçado (ver `RSYNC-NET-READINESS.md` e ADR-0012); requer custódia de chave
  fora do host, fingerprint SSH verificado e drill R1–R3 (full/PITR/offsite)
  em `bengal` descartável. Os custos de VPS cobrem o repo local; snapshots
  Contabo não comprovam PITR.
- **Operação:** setup inicial estimado 8–12 h (hardening/ingresso de workers,
  Patroni+etcd+PgBouncer+pgBackRest, observabilidade, PDB/taints/rollback);
  recorrência 4–8 h/mês (patches/upgrades, capacidade/alertas, 1 drill de
  restore mensal, rotação/segurança e incidentes à parte). O custo de
  incidentes e horas de plantão não está incluído.

## 4. Ordem recomendada (respeitando prioridades existentes)

1. **Antes de expandir:** concluir GitOps dos bridges, pgBackRest/WAL/PITR em
   `jaguar` (inclui backup/offsite e drill R1–R3), PgBouncer fase 1 e
   observabilidade/exporters; não comprar capacidade para contornar riscos de
   backup/observabilidade.
2. **Gate N-1 de apps:** aprovar e contratar **2 workers 8 CPU/16 GiB**
   (B1 Core VPS 8 como baseline econômico; B2 Performance se medição de CPU/IO
   justificar), com inventário/taints/domínios de falha, reservas, PDB e
   anti-affinity; manter `bengal` fora do pool de produção.
3. **Gate PostgreSQL HA:** após medir footprint/latência e aprovar orçamento
   separado, contratar 3 DB nodes + 3 DCS dedicados (C1; C2 se 8 GiB for
   insuficiente), configurar Patroni/etcd/fencing/synchronous standby,
   PgBouncer par, pgBackRest e observabilidade; não co-locar no `jaguar` nem
   contar DB nodes no N-1 dos apps.
4. **Reavaliar** preços/fatura (promoção de 24 meses, VAT, câmbio), horas
   reais de operação e crescimento RBX após 30 dias; só então considerar
   reutilização de `jaguar` como nó de banco ou upgrade de plano.
