# PgBouncer governado para o PostgreSQL compartilhado (ADR-0503)

**Status:** configuração/role preparados em `bootstrap/ansible/roles/pgbouncer`
e runbook; **não aplicado** em produção. Requer autorização da seção 7 do
relatório de pós-rollout e janela de canário.

## 1. Dimensionamento medido (snapshot 2026-12-31)

`pg_stat_activity` em `jaguar` antes/depois do restart do PostgreSQL:
- ~91 conexões totais em regime normal; após o restart ~62–96;
- `thalamus_app`: 20 idle no snapshot (15 após restart; 3 pods × pool r2d2 5);
- outros consumidores relevantes: `economicus` 11, `plausible` 11,
  `rbx_ledger_staging_app` 7, `zitadel` 7, `robson_testnet` 5, `pdns` 5,
  `rbx_market_graph_app` 4, `rbx_comms` 4, `robson` 4, `langfuse` 3, `cms` 2;
- `max_connections=300`, `superuser_reserved_connections=3`, `thalamus_app
  rolconnlimit=60`, `thalamus_migrator=3`; keepalive 60/10/3; memória livre
  ~22 GiB, PostgreSQL RSS ~2 GiB a ~90 conexões.

Regra de orçamento: `max_client_conn` absorve rajadas de clientes; conexões de
servidor nunca ultrapassam o menor dos limites: `max_db_connections`, role
`CONNECTION LIMIT` e orçamento global reservado para admin/migração.

## 2. Fase 1 — Thalamus (`bootstrap/ansible/roles/pgbouncer`)

- `listen_addr = 161.97.147.76,127.0.0.1`, `listen_port=6432`; UFW somente IPs
  dos nós k3s (`k3s_server + k3s_agents`).
- `[databases] thalamus = host=127.0.0.1 port=5432 dbname=thalamus
  pool_mode=transaction pool_size=20`.
- `auth_type=scram-sha-256`, `auth_file=/etc/pgbouncer/userlist.txt` (0600,
  gerado do pass `rbx/thalamus/db-password` e do admin
  `rbx/thalamus/pgbouncer-admin-password` em `delegate_to: localhost`, sem
  segredo no Git). Antes do canário, validar em ambiente descartável que a
  versão do pacote Ubuntu aceita a senha em texto claro no `auth_file` para
  SCRAM de cliente e servidor; o userlist usa 0600 e nunca é logado. O papel
  inclui assert de UFW ativo antes de expor `:6432` e nega a execução se o
  firewall estiver inativo.
- Limites: `max_client_conn=120`, `default_pool_size=20`, `min_pool_size=2`,
  `reserve_pool_size=5`, `reserve_pool_timeout=1`, `max_db_connections=25`,
  `server_idle_timeout=60`, `server_lifetime=3600`, `query_wait_timeout=5`,
  `client_idle_timeout=0` (não derrubar pools desktop ociosos),
  `tcp_keepalives_idle=60/interval=10/count=3` (detecta clientes órfãos),
  `max_prepared_statements=200`. O role exige PgBouncer >= 1.21 antes de
  escrever a configuração; versões anteriores não rastreiam prepared
  statements nomeados em transaction pooling.
- `pool_mode=transaction` exige que os clientes não usem estado de sessão,
  advisory locks de sessão ou prepared statements SQL que cruzem transações; o
  `thalamus-server` usa transações SQL curtas (migrações continuam diretas em
  `:5432` com `thalamus_migrator`).

### 2.1 Compatibilidade verificada com o Thalamus (código atual)

Revisão do `thalamus-postgres-adapter` (crate `postgres 0.19` /
`tokio-postgres 0.7.18` / `r2d2_postgres 0.18`) antes do canário:

- **Transações e locks:** todo acesso de runtime usa transações explícitas
  (`conn.transaction()`), com `SELECT ... FOR UPDATE` dentro da transação e
  `commit`/`rollback` antes de devolver a conexão ao pool; não há
  `PREPARE`/`EXECUTE` SQL, `LISTEN`, advisory locks, troca de role ou `SET`
  persistente. As poucas chamadas `execute`/`query` fora de `tx` são
  statements únicos em autocommit. Isso é compatível com transaction pooling.
- **Prepared statements:** os métodos `query`/`execute` com `&str` do
  `tokio-postgres` enviam `Parse` nomeado (`sN`), executam e fecham (`Close`)
  no drop do `Statement`; não há cache de statements entre operações. O
  PgBouncer >= 1.21 com `max_prepared_statements=200` rastreia e reescreve
  esses statements entre conexões de servidor, mantendo o conjunto fixo de
  queries do adapter abaixo do LRU. Sem esse parâmetro, o modo transação
  rejeita prepared statements nomeados.
- **SCRAM e `NoTls`:** `tokio-postgres` suporta SCRAM-SHA-256 sem TLS. O
  `auth_type=scram-sha-256` com senha em texto claro no `userlist.txt` (0600)
  é suportado pelo PgBouncer e permite autenticar tanto o cliente quanto o
  backend PostgreSQL em SCRAM; o usuário admin `pgbouncer` segue a mesma
  regra. O tráfego app→PgBouncer→PostgreSQL continua **sem TLS** (`NoTls`);
  SCRAM protege a senha, não os dados em trânsito. TLS mútuo/`sslmode=require`
  é um gate separado antes de expor o pooler fora da rede k3s/UFW.
- **Recuperação após restart/failover do pooler:** o pool r2d2 usa
  `test_on_check_out(true)` (explícito no adapter) e o manager valida cada
  conexão com `simple_query("")`; sockets mortos são descartados e substituídos
  com `connection_timeout=5s`. `probe()`/`/readyz` usa o mesmo caminho. Um
  restart do PgBouncer pode falhar a primeira tentativa de um pool que ainda
  não detectou o EOF, mas a validação no checkout evita reutilizar a conexão
  morta; não há retry de inferência implícito nesse caminho.
- **Migrações/DDL:** continuam diretas em `:5432` com `thalamus_migrator`,
  fora do PgBouncer. Após migração que altere tipos/colunas, executar
  `RECONNECT thalamus` no console admin do PgBouncer (ou reiniciar o pooler
  em janela) antes do canário, para evitar `cached plan must not change
  result type` em statements preparados no backend.
- **Risco residual:** a conexão do adapter é síncrona e roda em thread
  `off_runtime`; sob saturação do pooler, `query_wait_timeout=5` pode
  transformar espera em erro de operação. O canário deve medir
  `clients_waiting`, `maxwait` e erros de checkout antes de expandir para os
  demais bancos.

## 3. Expansão futura por serviço (após medição de pico de 7 dias)

| Banco/serviço | Baseline medido | Cap backend inicial (proposto) | Observação |
|---|---:|---:|---|
| thalamus | 15–20 | 25 | fase 1; role limit 60 |
| economicus | 11 | 12 | medir pico antes de ativar |
| plausible | 11 | 12 | medir pico antes de ativar |
| rbx_ledger_staging | 7 | 8 | separar staging de produção |
| zitadel | 7 | 8 | login crítico; validar reconexão |
| robson_testnet | 5 | 6 | isolado |
| pdns | 5 | 6 | escrita DNS; validar failover |
| rbx_market_graph | 4 | 5 | — |
| rbx_comms | 4 | 5 | — |
| robson | 4 | 5 | — |
| langfuse | 3 | 4 | — |
| cms | 2 | 3 | — |

Soma dos caps backend ~99 + margem de admin/migração; mantém
`max_connections=300` com headroom. Cada banco só é migrado após confirmar
pico real e ter rollback de Endpoint para `:5432`.

## 4. Rollout e rollback

1. Autorizar e executar `ansible-playbook pgbouncer.yml -i
   inventory/hosts.yml` (sem restart do PostgreSQL).
2. Verificar `pg_isready -h 127.0.0.1 -p 6432`, `SHOW POOLS`/`SHOW STATS`,
   conexões backend em `pg_stat_activity` e logs de autenticação.
3. Em mudança separada, apontar o Endpoint `thalamus-postgres` para
   `161.97.147.76:6432` (porta 5432 do Service preservada para os clientes) e
   executar um teste sintético mínimo + `rollout_check` do Mint.
4. **Rollback:** reverter o Endpoint para `:5432`, drenar/parar `pgbouncer`;
   nenhuma mudança de schema/DB é feita pelo pooler.

## 5. Métricas e alertas necessários

Exportar (via `pgbouncer_exporter` ou endpoint de stats) `pgbouncer_pools`,
`pgbouncer_stats`, `clients_waiting`, `maxwait`, `avg_query_time`,
`server_connections` por database/user; alertar para `clients_waiting > 0`,
`query_wait_timeout`, `max_db_connections` próximo do cap e erros de auth.
Até o exporter existir, consultar `SHOW POOLS; SHOW STATS;` no runbook de
plantão; não inferir saúde apenas do `pg_isready`.
