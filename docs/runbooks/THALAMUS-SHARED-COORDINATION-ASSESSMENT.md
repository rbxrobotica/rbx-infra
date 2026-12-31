# Thalamus — avaliação de coordenação compartilhada e HA (P2, 2026-12-31)

**Status:** investigação read-only; nenhuma mudança de infraestrutura
executada. Decisão de arquitetura requer ADR/aprovação própria.

## Constatações do ambiente real

- O cluster k3s tem apenas a StorageClass `local-path` (`rancher.io/local-path`,
  RWO, `WaitForFirstConsumer`); não há RWX (NFS/SeaweedFS/Ceph/Longhorn) nem
  StorageClass replicado. Os dois PVCs de afinidade (`mint-deepseek-route-affinity`
  e `thalamus-caue-route-affinity`) estão Bound em `local-path`, presos ao nó
  `tiger`; a perda do nó/volume perde afinidade, ledger de exposição, respostas
  cifradas e leases.
- `thalamus-server` roda 1 réplica (Recreate/RollingUpdate 25%/25%) em `altaica`;
  `mint-deepseek` roda 2 réplicas no mesmo nó `tiger` (mesmo PVC RWO);
  `thalamus-caue` roda 1 réplica em `tiger` (Recreate, sem readiness probe).
  Os pods de política `mint-policy`/`caue-policy` também são 1 réplica cada.
- PostgreSQL é externo em `jaguar` (`161.97.147.76:5432`, único host, tainted
  analytics), usando Endpoints sem selector; há pgBackRest local/offsite
  previsto em ADR-0012, mas backup/restore devem ser verificados antes de
  declarar continuidade.
- Capacidade: `tiger` e `altaica` 4 vCPU/8 GiB com uso alto de memória;
  `sumatrae` acima de 100% reportado; `jaguar` 8 vCPU/24 GiB dedicado a analytics.
  Não há folga N-1 comprovada para espalhar gateways/servidores.

## Opções avaliadas

### A. PostgreSQL compartilhado (recomendado como alvo)

Usar o PostgreSQL já disponível em `jaguar` (ou cluster PostgreSQL dedicado com
réplica/HA) como store transacional de coordenação e ledger, com fencing por
linha/lease e transações reais entre réplicas/nós.

- **Prós:** infraestrutura já existente; transações/fencing reais; evita SQLite
  sobre rede; permite múltiplos pods em nós distintos; auditoria/backup pelo
  mesmo mecanismo do Thalamus.
- **Requisitos:** o bridge Python gerado é single-file/stdlib e a imagem
  `python:3.12-slim-bookworm` não traz driver PostgreSQL; alternativas:
  (1) instalar cliente Python (`psycopg`/driver leve) e configurar DSN/secret
  no bridge — muda imagem/secret e aumenta superfície; ou (2) expor uma API de
  coordenação/ledger no Thalamus server (control plane) e o bridge chamar via
  HTTP autenticado — preserva o Bridge sem driver, mas adiciona latência e
  acopla disponibilidade do Thalamus; ou (3) mover a coordenação para um
  sidecar/serviço de coordenação com contrato estável. Exige ADR e teste de
  partição/fencing.
- **Gate:** credenciais/DB role dedicado, migrações próprias, PITR/backup,
  limites de conexão (já há timeouts/restarts no host atual).

### B. Storage RWX no cluster (NFS/SeaweedFS/Ceph/Longhorn)

Fornecer volume compartilhado entre nós para o SQLite atual.

- **Prós:** reutiliza o código SQLite/coordination já testado (72 testes) sem
  driver novo.
- **Contras/riscos:** SQLite com WAL/locking sobre NFS/RWX não é garantidamente
  seguro (POSIX locks, fsync, cache de página, split-brain em partição); exigiria
  storage RWX novo, capacidade/custo e operação; ainda assim não resolve
  partição de rede sem fencing robusto. Só aceitável com validação específica e
  possivelmente `PRAGMA locking_mode`/backup; não recomendado como primeira
  opção.
- **Gate:** provisionar storage RWX (não existe hoje), testar falhas de nó/rede,
  custo/capacidade em `tiger`/`altaica`.

### C. Manter SQLite no mesmo nó + alta disponibilidade do nó

Fixar réplicas no mesmo nó (`tiger`) e usar PVC local-path, com backup
frequente/replicação de volume e failover manual.

- **Prós:** menor mudança; já funciona e está documentado no PR #503.
- **Contras:** não atende "evitar dependência de único nó" — perda de `tiger` ou
  do disco derruba ambos os gateways e o ledger; Mint/Cauê sem HA real;
  RPO depende de backup manual (não há cópia automática do SQLite).
- **Gate:** aceitável apenas como mitigação transitória documentada, não como
  HA real.

### D. Coordenação por sidecar/serviço dedicado em `jaguar`/cluster

Serviço de coordenação/ledger (ex.: pequeno serviço Rust/Go ou extensão do
Thalamus server) atrás de contrato de leases transacionais, replicado ou com
PostgreSQL por trás.

- **Prós:** desacopla o bridge do driver PostgreSQL; pode ter fencing forte e
  métricas centralizadas; evita expor o DB diretamente aos pods de desktop.
- **Contras:** mais um componente para operar/monitorar; precisa de HA própria
  (não pode ser single pod) e de autenticação entre bridge e serviço.
- **Relação com A:** é uma forma de implementar A sem driver no bridge; pode ser
  a evolução natural do `/readyz`/coordenação atual.

## Recomendação desta rodada

1. **Não** declarar HA real enquanto PVCs forem `local-path` em `tiger` e o
   PostgreSQL for host único em `jaguar`.
2. Preparar ADR de coordenação compartilhada escolhendo entre A (PostgreSQL
   direto/serviço) e D (serviço de coordenação com PostgreSQL), mantendo SQLite
   apenas como modo single-node documentado; B fica descartado salvo validação
   explícita de locking/fsync; C é mitigação transitória.
3. Antes de qualquer implementação: validar `pgbackrest info/check` e um restore
   drill em `bengal`; medir latência/limites de conexão do PostgreSQL;
   definir fencing (token monotônico + transação atômica) e budget de tentativas.
4. Enquanto P2 não estiver implementado: manter Mint/Cauê no mesmo nó com
   `maxUnavailable: 0`/drain, backup pré-rollout do SQLite (procedimento
   `rollout_check.py`), alertas para falha de PVC/nó e processo de recuperação
   manual documentado.
