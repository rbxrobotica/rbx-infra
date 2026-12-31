# Thalamus — causa raiz dos restarts de `thalamus-server` e `mint-policy` (2026-12-30)

**Status:** investigação read-only concluída com evidência de
Prometheus/Loki/kube-state-metrics, logs dos hosts e logs do PostgreSQL em
`jaguar`. Correções de conexão foram aplicadas em 2026-12-31 com autorização
explícita do operador; este documento registra evidências, hipóteses
descartadas e gates restantes.

## 1. Resumo executivo

Os 36 restarts de `thalamus-server` e os 26 de `mint-policy` não foram causados
por timeout curto de probe nem por falta de memória/CPU do PostgreSQL em
`jaguar`. A causa direta é uma combinação de **reboots de host** com o
**limite de conexões por role** e conexões TCP órfãs após o reboot:

1. **Reboots de hosts do cluster** em 2026-12-30 (UTC, confirmados por reset de
   `node_boot_time_seconds`, `last -x` e `journalctl`):
   - `jaguar` (161.97.147.76, host PostgreSQL compartilhado): **00:29:37**;
   - `sumatrae` (5.189.178.212): **06:40:31**;
   - `tiger` (158.220.116.31, hospeda `mint-policy`): **11:51:41**;
   - `altaica` (173.212.246.8, hospeda `thalamus-server`): **13:31:40**;
   - `bengal` (164.68.96.68) na véspera: **2026-12-29 16:58:28**.
   Os boots não têm sequência de shutdown nos logs (`last -x` mostra apenas
   entradas `reboot system boot`; o journal anterior termina abruptamente),
   indicando reboot forçado/ externo ou falha de host, não desligamento
   gracioso. O kernel `6.8.0-155` já estava instalado desde 2026-12-10; o
   unattended-upgrades está habilitado, mas `Automatic-Reboot` está comentado
   (`false`) em `/etc/apt/apt.conf.d/50unattended-upgrades`. A causa primária
   do reboot em si permanece sob investigação do provedor/host.
2. O PostgreSQL em `jaguar` tem **`max_connections = 200`** e o role
   **`thalamus_app` tem `rolconnlimit = 25`**. Os três Deployments que usam
   `thalamus_app` (`thalamus-server`, `mint-policy`, `caue-policy`) mantêm pools
   `r2d2` com `max_size(5)`; após um reboot de nó, as conexões TCP antigas ficam
   **half-open** no servidor até o keepalive do sistema operacional expirar.
   O PostgreSQL estava com `tcp_keepalives_idle = 0` (default do SO, ~2 horas),
   então as conexões antigas continuaram ocupando o limite de 25 vagas do role.
3. O log do PostgreSQL em `jaguar` registra diretamente o erro real:
   `FATAL: too many connections for role "thalamus_app"` de
   **2026-12-30 13:00:29 CET (12:00:29 UTC)** a **16:26:45 CET (15:26:45 UTC)**,
   ~970 recusas. O primeiro erro ocorre 9 minutos após o boot de `tiger`
   (11:51:41 UTC) e o último ~5 minutos após o fim do keepalive de ~2h do boot
   de `altaica` (13:31:40 UTC). `mint-policy` voltou a subir às 13:52:40 UTC
   (~2h após o boot de `tiger`) e `thalamus-server` às 15:31:51 UTC (~2h após o
   boot de `altaica`), exatamente o padrão de expiração do TCP keepalive.
4. Na mesma janela o limite global de 200 conexões também foi esgotado durante
   a tempestade de reconexão de todo o cluster: outros serviços registraram
   `FATAL: remaining connection slots are reserved for roles with the
   SUPERUSER attribute` (`SQLSTATE 53300`) em 13:39–13:44 UTC
   (`rbx-identity`, `langfuse`, `rbx-cms`) e o log PostgreSQL tem 176 linhas
   desse erro só na hora 14:xx CET.
5. `thalamus-server` e `mint-policy` usam o mesmo binário `thalamus-core` com
   pool `r2d2` `max_size(5)` e `connection_timeout(5s)`. O wrapper `r2d2`
   substitui o erro PostgreSQL real por `connection pool error: timed out
   waiting for connection` e o binário executa `std::process::exit(1)`,
   entrando em CrashLoopBackOff até o keepalive liberar as vagas. O probe
   direto adicionado no PR #28 do `thalamus-core` passa a expor o erro real do
   PostgreSQL no próximo rollout.

## 2. Evidência por componente

### PostgreSQL (`jaguar`) — logs e estado

- `SHOW max_connections` = **200**; `superuser_reserved_connections = 3`;
  `shared_buffers = 128MB`; `work_mem = 4MB`; `effective_cache_size = 4GB`;
  `max_worker_processes = 8`; host com 24 GiB RAM (~22 GiB disponíveis),
  PostgreSQL usando ~2 GiB RSS para ~90 conexões.
- `thalamus_app`: `rolconnlimit = 25`; `rolconfig =
  {statement_timeout=30s, idle_in_transaction_session_timeout=10s}`;
  `thalamus_migrator`: `rolconnlimit = 3`.
- `tcp_keepalives_idle/interval/count = 0/0/0` até 2026-12-31.
- Log PostgreSQL (`postgresql-16-main.log`):
  - 2026-12-30 13:00:29–16:26:45 CET: recusas
    `too many connections for role "thalamus_app"`, 970 ocorrências
    (312 na hora 13, 294 na 14, 240 na 15, 124 na 16);
  - 2026-12-30 14:xx CET: 176 linhas de
    `remaining connection slots are reserved for roles with the SUPERUSER attribute`.
- `schema_migrations` antes do rollout: somente `0001` a `0007`.
- **pgBackRest não está instalado** em `jaguar` (`pgbackrest` inexistente,
  sem `/etc/pgbackrest` ou timers systemd), apesar do ADR-0012/runbook. O dump
  lógico pré-rollout do banco `thalamus` foi criado e teve restore verificado
  em PostgreSQL descartável; PITR/backup físico permanece gap de HA.

### `thalamus-server`

- Pod `thalamus-server-5b85c5bb87-cmj7k`, nó `altaica`, imagem antiga
  `ghcr.io/rbxrobotica/thalamus-core:sha-bc7ca57`, **36 restarts** no total.
- Último término: `exitCode: 1`, `reason: Error`, `finishedAt:
  2026-12-30T15:26:47Z`; startup saudável seguinte em `15:31:51Z`.
- Log Loki: `fatal: durable audit store configured but unreachable:
  connection pool error: timed out waiting for connection: db error`,
  precedido por erros `r2d2` a partir de **13:35:50–13:35:55 UTC**, quatro
  minutos após o boot de `altaica` (13:31:40).
- Eventos de probe `context deadline exceeded` existem, mas os términos recentes
  são exit 1 do próprio binário. Terminações históricas com código 137 não
  coincidem com `node_vmstat_oom_kill > 0` nem com condição
  `MemoryPressure=True`.
- `altaica` antes do reboot tinha ~570–729 MiB de memória disponível (de 8 GiB)
  e load1 até ~19; após o reboot subiu para ~1,5–2,8 GiB livres. A saturação
  agrava startup/probes, mas o bloqueio persistente foi o limite de conexões.

### `mint-policy`

- Pod `mint-policy-878d9b7f-vtrxq`, nó `tiger`, mesma imagem/base
  `thalamus-core`, **26 restarts** no total.
- O pod foi recriado em **2026-12-30T12:00:08Z**, após o boot de `tiger` às
  11:51:41; o primeiro `fatal` de banco é **12:02:31 UTC**, imediatamente após
  o primeiro `too many connections for role "thalamus_app"` do PostgreSQL
  (13:00:29 CET = 12:00:29 UTC).
- Último término: `exitCode: 1`, `reason: Error`, `finishedAt:
  2026-12-30T13:47:37Z`; startup saudável seguinte em `13:52:40Z`.
- `tiger` também estava saturado antes do reboot (CPU ~97%, load1 ~20,
  memória disponível ~2 GiB de 8 GiB), mas continuou operando após o reboot;
  o bloqueio persistente foi a indisponibilidade de vagas no PostgreSQL.

### Capacidade e probes

- Nós `tiger`/`altaica`/`sumatrae` têm 4 vCPU/8 GiB e estavam com alta
  saturação de memória/CPU; não há folga N-1 comprovada.
- `jaguar` (8 vCPU/24 GiB) ficou ocioso durante a janela (load1 0,2–1,8,
  memória livre ~22 GiB), descartando falta de recurso do host PostgreSQL como
  causa dos timeouts.
- Probes não causaram os exit 1 recentes; a folga de probe no PR #504
  (`startupProbe`, liveness 5 s, readiness 5 s) é mitigação secundária.

## 3. Causa raiz e contribuintes

**Causa direta:** reboots forçados de `tiger` e `altaica` deixaram conexões TCP
half-open de `thalamus_app` no PostgreSQL; com `rolconnlimit=25`,
`tcp_keepalives=0` (~2h) e três pools de 5 conexões, os pods reiniciados não
conseguiam abrir novas conexões até o keepalive expirar. O `r2d2` mascarava o
`too many connections for role` como timeout de 5 s e o processo saía com
código 1. A tempestade de reconexão de todo o cluster também esgotou
`max_connections=200` em 13:39–14:47 UTC, afetando outros serviços.

**Contribuintes:**

- `thalamus_app` com limite 25 apertado para 3 pods + conexões órfãs;
- TCP keepalive do PostgreSQL desabilitado (default ~2h) e ausência de
  `idle_session_timeout`;
- `max_connections=200` sem PgBouncer/limite por serviço diante de uma frota
  compartilhada com ~91 conexões em regime normal e dezenas de serviços;
- nós de trabalho 4 vCPU/8 GiB saturados;
- `thalamus-core` sem retry de inicialização do store durável (fail-fast é
  intencional para auditoria, mas transforma indisponibilidade transitória em
  crash loop);
- pgBackRest ausente em `jaguar`, contrariando o runbook de backup/PITR.

## 4. Correções aplicadas em 2026-12-31 (autorizadas)

- `ALTER ROLE thalamus_app CONNECTION LIMIT 60` em `jaguar` (efetivo para novas
  conexões; sem restart).
- `/etc/postgresql/16/main/conf.d/rbx-postgresql-tuning.conf` atualizado e
  recarregado: `tcp_keepalives_idle=60`, `tcp_keepalives_interval=10`,
  `tcp_keepalives_count=3` (detecção de peers mortos em ~90 s em vez de ~2h).
- Mesmo arquivo atualizado para `max_connections=300` e PostgreSQL reiniciado
  de forma controlada em 2026-12-31 ~19:34 UTC: `SHOW max_connections = 300`
  ativo, `tcp_keepalives 60/10/3` confirmados em sessão TCP, conexões ~62
  logo após o restart (sem esgotamento); `thalamus-server` e gateways
  permaneceram prontos/reconectaram.
- Dump lógico pré-rollout do banco `thalamus` com restore verificado em
  PostgreSQL descartável; backups de manifests e SQLite dos gateways em
  `/home/psyctl/merovelis/backups/thalamus-rollout-20261231`.
- Migrações `0008`–`0010` aplicadas com `thalamus_migrator` em 2026-12-31
  (20:22–20:23 CET); rollout Thalamus Core/policies/Mint/Cauê executado
  conforme `THALAMUS-ROLLOUT-2026-12-31.md` (detalhes na seção de execução do
  runbook).

## 5. Ações recomendadas remanescentes

1. Confirmar com o provedor/host a origem dos reboots forçados e implementar
   janela de manutenção com `cordon`/`drain`/PDB e quórum de etcd.
2. Aplicar `max_connections=300` em janela controlada e validar memória/RSS;
   instalar PgBouncer e limites por serviço antes de escalar mais réplicas.
3. Instalar/validar pgBackRest com restore drill; sem isso não declarar HA/PITR.
4. Monitorar `too many connections for role`, `remaining connection slots`,
   saturação de nós e latência do etcd; alertar também para falha do CronJob.
5. Manter o probe direto do PR #28 no próximo rollout para que falhas de
   conexão apareçam com o erro PostgreSQL real.

## 6. Lacunas de evidência

- Origem (provedor, host ou ação externa) dos reboots abruptos ainda não foi
  determinada; não há mensagem de shutdown gracioso nos logs dos nós.
- pgBackRest não existe em `jaguar`; o backup disponível é lógico (dump
  `thalamus`), sem WAL/PITR.
