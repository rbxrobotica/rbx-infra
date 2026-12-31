# Thalamus — causa raiz dos restarts de `thalamus-server` e `mint-policy` (2026-12-30)

**Status:** investigação read-only concluída com evidência de
Prometheus/Loki/kube-state-metrics; nenhuma mudança de infraestrutura,
restart, migração, backup ou teste de inferência foi executado. A causa dos
reboots dos hosts ainda depende de logs do sistema operacional (acesso
read-only ao host/PostgreSQL solicitado separadamente).

## 1. Resumo executivo

Os 36 restarts de `thalamus-server` e os 26 de `mint-policy` não foram
causados por timeout curto do probe nem por falha de CPU/memória do
PostgreSQL em `jaguar`. A cadeia observada é:

1. **Reboots de hosts do cluster** em 2026-12-30 (horário UTC, confirmado por
   reset de `node_boot_time_seconds`):
   - `jaguar` (161.97.147.76, host do PostgreSQL compartilhado): **00:29:37**;
   - `sumatrae` (5.189.178.212): **06:40:31**;
   - `tiger` (158.220.116.31, hospeda `mint-policy`): **11:51:41**;
   - `altaica` (173.212.246.8, hospeda `thalamus-server`): **13:31:40**;
   - `bengal` (164.68.96.68) na véspera: **2026-12-29 16:58:28**.
   A sequência escalonada sugere manutenção/atualização de sistema dos hosts,
   mas a origem exata (unattended-upgrades, atualização de kernel, provedor ou
   ação manual) não é comprovável sem `/var/log/apt`, `journalctl` e logs do
   provedor.
2. Após cada reboot, os pods reiniciados (incluindo `mint-policy` em `tiger` e
   `thalamus-server` em `altaica`) tentaram reconectar ao PostgreSQL
   compartilhado em `jaguar`. A configuração Ansible fixa
   **`max_connections = 200`**
   (`bootstrap/ansible/roles/paradedb/files/rbx-postgresql-tuning.conf`), sem
   PgBouncer nem limite por role/serviço.
3. O esgotamento de slots é comprovado diretamente por erros `SQLSTATE 53300`
   de outros serviços na janela de 13:39–13:44 (e não por restart do host
   `jaguar`, cujo boot foi apenas às 00:29:37):
   - `rbx-identity` (`zitadel`): **13:39:58–13:40:05**;
   - `langfuse`: **13:39:59** e **13:44:35**;
   - `rbx-cms`: **13:41:03** e **13:43:46**.
   Para `thalamus-server`/`mint-policy`, os logs atuais não mostram o texto
   PostgreSQL bruto (o wrapper `r2d2` o substitui por timeout), então a
   atribuição a `53300` nesses dois pods é inferência sustentada pelo timing e
   pelo mecanismo compartilhado; o probe direto do PR #28 passará a expor o
   erro real e os logs do PostgreSQL devem confirmar o histórico.
4. `thalamus-server` e `mint-policy` usam o mesmo binário com pool `r2d2`
   `max_size(5)` e `connection_timeout(5s)`. Quando o `pool.get()` falha, o
   binário registra apenas `connection pool error: timed out waiting for
   connection` e executa `std::process::exit(1)`. O erro PostgreSQL real
   (`FATAL: remaining connection slots are reserved for roles with the
   SUPERUSER attribute`) ficou encoberto pelo wrapper do pool.
5. Como o processo sai com código 1 ao subir, o kubelet entra em
   `CrashLoopBackOff` até vagas de conexão serem liberadas. Isso explica os
   ciclos de ~5 minutos observados em `mint-policy` (12:02–13:47) e
   `thalamus-server` (13:35–15:26) e o último startup bem-sucedido em
   13:52:40 e 15:31:51, respectivamente.

## 2. Evidência por componente

### `thalamus-server`

- Pod `thalamus-server-5b85c5bb87-cmj7k`, nó `altaica`, imagem antiga
  `ghcr.io/rbxrobotica/thalamus-core:sha-bc7ca57`, **36 restarts** no total.
- Último término: `exitCode: 1`, `reason: Error`, `finishedAt:
  2026-12-30T15:26:47Z`; startup saudável seguinte em `15:31:51Z`.
- Log Loki: `fatal: durable audit store configured but unreachable:
  connection pool error: timed out waiting for connection: db error`,
  precedido por erros `r2d2` a partir de **13:35:50–13:35:55 UTC**, quatro
  minutos após o boot de `altaica` (13:31:40).
- Eventos de probe `context deadline exceeded` existem, mas os termos recentes
  são exit 1 do próprio binário. Terminações históricas com código 137 não
  coincidem com `node_vmstat_oom_kill > 0` nem com condição
  `MemoryPressure=True`; não há evidência de OOM como causa desta janela.
- O pod está em `altaica`, cuja memória disponível antes do reboot ficou em
  ~570–729 MiB (de 8 GiB) e chegou a load1 ~19; após o reboot subiu para
  ~1,5–2,8 GiB livres. A saturação do nó agrava startup/probes, mas não
  explica os erros de conexão do PostgreSQL por si só.

### `mint-policy`

- Pod `mint-policy-878d9b7f-vtrxq`, nó `tiger`, mesma imagem/base
  `thalamus-core`, **26 restarts** no total.
- O pod foi recriado em **2026-12-30T12:00:08Z**, após o boot de `tiger` às
  11:51:41; o primeiro `fatal` de banco é **12:02:31 UTC**.
- Último término: `exitCode: 1`, `reason: Error`, `finishedAt:
  2026-12-30T13:47:37Z`; startup saudável seguinte em `13:52:40Z`.
- `tiger` também estava saturado antes do reboot (CPU ~97%, load1 ~20,
  memória disponível ~2 GiB de 8 GiB), mas continuou operando após o reboot;
  o bloqueio persistente foi a indisponibilidade de vagas no PostgreSQL.

### PostgreSQL (`jaguar`)

- `jaguar` (8 vCPU/24 GiB) não mostra falha de host na janela: memória
  disponível ~21,8–22,2 GiB, load1 0,2–1,8, CPU ~6–17%, sem pressão de memória
  e sem reboot depois de 00:29:37 (o reboot das 00:29 explica a indisponibilidade
  das 00:30–00:31, quando o PostgreSQL ficou subindo).
- A configuração gerenciada fixa `max_connections = 200`; o host é
  compartilhado por vários bancos/serviços (`thalamus`, `litellm`,
  `economicus`, `plausible`, `rbx-cms`, `rbx-identity`, `langfuse`, entre
  outros) via Endpoints sem selector.
- Não há evidência, nos dados coletados, de falha de disco/rede ou de
  corrupção no host. O que falta inspecionar diretamente (requer acesso
  read-only ao host/PostgreSQL) é: `SHOW max_connections`, contagem de
  conexões por role/aplicação, logs do PostgreSQL em 12:02–13:50, unidades de
  manutenção/reboot e `pgbackrest info`/último restore.

### Por que a hipótese de timeout curto foi descartada

- O pool já espera 5 s; o PostgreSQL rejeita novas conexões imediatamente com
  `SQLSTATE 53300` quando os slots acabam. Aumentar ou diminuir o timeout não
  cria slots nem impede o thundering herd de reconexão após reboot.
- O probe de readiness/liveness não causou exit 1; ele apenas pode adicionar
  eventos `context deadline exceeded` sob CPU saturada. A folga de probe
  (readiness 5 s, liveness 2 s) no PR #504 é uma mitigação secundária para
  evitar kills/ruído falsos sob carga, não a correção da causa raiz.

## 3. Causa raiz e contribuintes

**Causa direta:** reinícios de pods causados por reboots de host +
esgotamento de conexões do PostgreSQL compartilhado (`max_connections=200`)
durante a reconexão em massa, com esgotamento comprovado por `53300` em
múltiplos serviços em 13:39–13:44 e correlação temporal forte para os ciclos de
`mint-policy`/`thalamus-server`; o `thalamus-core` falha rápido (exit 1) e o
erro real do PostgreSQL é mascarado pelo timeout genérico do `r2d2`. A
confirmação do erro exato nesses dois pods depende dos logs do PostgreSQL e do
probe direto do PR #28.

**Contribuintes:**

- PostgreSQL compartilhado único em `jaguar`, sem PgBouncer, sem limite de
  conexões por role/aplicação e com orçamento de conexões insuficiente para
  o número de serviços e réplicas atuais.
- Nós `tiger`/`altaica`/`sumatrae` com 4 vCPU/8 GiB e saturação de
  memória/CPU, aumentando tempo de startup e risco de probes expirados.
- Reboots de hosts sem drenagem coordenada nem janela de manutenção visível
  no GitOps; a origem exata precisa ser confirmada nos logs dos hosts.
- `thalamus-server` e `mint-policy` sem retry de inicialização do store
  durável (fail-fast é intencional para auditoria, mas transforma indisponibilidade
  transitória em crash loop).

## 4. Ações recomendadas e ordem

1. **Antes de qualquer rollout (read-only, requer autorização):**
   - confirmar nos hosts a origem dos reboots (`journalctl --list-boots`,
     `/var/log/apt/history.log`, `unattended-upgrades`, logs do provedor);
   - inspecionar no PostgreSQL `max_connections`, `pg_stat_activity` por
     role/application, logs de 12:02–13:50, `pgbackrest info` e `check`;
   - confirmar se há manutenção/reboot programado para a janela.
2. **Mitigação operacional (requer autorização própria):**
   - PgBouncer (transaction pooling) ou orçamento de conexões por serviço/role
     e revisão de `max_connections` com memória disponível; evitar aumento
     cego de conexões;
   - política de manutenção de nós com `cordon`/`drain`, PDB e quórum de etcd;
     não reiniciar múltiplos nós de control-plane em sequência curta;
   - monitors/alertas para `remaining connection slots`, taxa de reconexão e
     saturação de `tiger`/`altaica`/`sumatrae`.
3. **Código (PR #28 do `thalamus-core`, já em revisão):**
   - probe direto com o mesmo timeout de 5 s antes do pool, para expor o erro
     PostgreSQL real no próximo startup (em vez de só o timeout do `r2d2`);
   - heartbeat/lease de execução (`execution_claimed_at`) para que runs longos
     legítimos não sejam recuperados como `outcome_unknown` durante a janela de
     15 min; `outcome_unknown` continua terminal e nunca é reexecutado.
4. **Depois da estabilização:** rollout faseado de `thalamus-core`/gateways
   conforme `THALAMUS-ROLLOUT-2026-12-31.md`, com nova verificação de conexões
   e `rollout_check.py`.

## 5. Lacunas de evidência

- Logs dos hosts (`journalctl`, apt/unattended) e do PostgreSQL não foram
  lidos diretamente; o acesso SSH/agent não estava disponível na sessão.
- Não foi possível confirmar `pgbackrest info`/restore nem a lista de
  conexões ativas no momento do incidente; a conclusão de esgotamento de slots
  vem dos erros `SQLSTATE 53300` de múltiplos serviços e da configuração
  `max_connections = 200`.
- Não há métrica de `pg_stat_activity`/pooler no Prometheus atual; adicionar
  exporter/PgBouncer é parte da recomendação de HA/observabilidade.
