# Thalamus — ledger SQLite, respostas cifradas e armazenamento (P2)

**Status:** investigação e endurecimento operacional do SQLite executados em
2027-01-02; decisão arquitetural registrada em rbx-governance **ADR-0506**
(PostgreSQL HA via coordination API como alvo; SQLite single-node endurecido
como modo interino). Nenhuma migração arquitetural foi executada nesta rodada.

## 1. Incidente `sqlite3 disk I/O error` (2027-01-02)

- Durante o rollout P1/P3, depois de ~15 min de retenção, `begin` executava um
  único `UPDATE` apagando 18 respostas expiradas (~35 MiB de ciphertext em
  BLOBs, modo WAL); a operação retornou `sqlite3.OperationalError: disk I/O
  error` dentro da transação de `begin`, e todos os novos `/responses`
  passaram a retornar HTTP 503 `gateway_unavailable` sem dispatch.
- Evidência coletada em produção (cópia read-only/temporária e testes em
  transação com rollback):
  - o arquivo estava em WAL, `synchronous=2` (FULL), `busy_timeout=5000`,
    `wal_autocheckpoint=1000`, `auto_vacuum=0`, `page_size=4096`;
  - `UPDATE` em massa dos 18 BLOBs falhava com `disk I/O error`, enquanto
    atualizar cada linha individualmente em transações separadas funcionou;
  - em cópia temporária, o mesmo purge em massa passou em modo `DELETE` e em
    lotes pequenos; a falha foi reproduzida em um estado de cópia logo após o
    incidente, sem erro de permissão/disco cheio (42 GiB livres, 134 MiB no
    banco). A causa exata no nível do SO não ficou conclusiva; o padrão é
    compatível com estouro/erro de I/O WAL sob transação grande de reescrita
    de páginas de BLOBs e concorrência das duas réplicas no mesmo volume.
- Correção aplicada (PR #517): purge em **lotes limitados** (4 linhas por
  request), cada linha em **transação isolada**, com falha registrada em
  `response_purge_failed` e sem bloquear o ledger (linha expirada permanece
  não-replayable por `response_expires <= now`).

## 2. Estado medido do armazenamento (2027-01-02; atualizado após P2/P3)

- Banco Mint após manutenção/purga e métricas P3 (2027-01-02): **139.669.504
  bytes** (~133,2 MiB; `page_count=34099`, `freelist_count=32923` ~128,6 MiB
  de páginas livres reutilizáveis), **WAL 0 em repouso**,
  `expired_responses=0`, `storage_up=1`, `thalamus_ready=1`; respostas
  cifradas ativas limitadas a 128 MiB/12 MiB por resposta. Entregas no ledger:
  391 `delivered`, 1 `interrupted`, 700 `unknown` históricos; 1092
  `completed_no_replay`, 11 `not_executed`; custo monitorado acumulado
  ~3.964.910 micros (ADR-0031, não faturado). Cauê ~1.9 MiB com WAL 0,
  expirados 0. Alertas `RBXThalamusDesktopDatabaseLarge` (>800 MiB) e
  `RBXThalamusDesktopWALLarge` (>64 MiB) ativos; dashboard Grafana
  `thalamus-operational` expõe banco/WAL/freelist/expiração. Incidente
  original ~10h após ativação registrou 134 MiB (`freelist_count=22693`),
  20 respostas armazenadas (~42 MiB), 335 entregas, 1 interrompida e 700
  históricos `unknown`.
- `local-path` RWO preso a `tiger`; duas réplicas Mint no mesmo nó/volume;
  Cauê ~1.9 MiB. PVC 1 GiB, host com 42 GiB livres.
- O arquivo SQLite **não encolhe** após purge (`auto_vacuum=0`): o freelist é
  reutilizado por novas respostas; o tamanho tende ao pico de ciphertext
  armazenado (limite 128 MiB) + overhead, dentro do PVC, mas sem folga para
  elevar muito o teto sem redimensionar/arquivar.
- `synchronous=FULL` em cada conexão; conexões são abertas por transação;
  WAL fica em 0 em repouso (checkpoint ao fechar conexões), mas sob carga
  concorrente pode crescer até `wal_autocheckpoint`/checkpoint.

## 3. Endurecimento operacional implementado (SQLite interino)

- **Purge contínuo mesmo sem tráfego:** thread daemon no bridge executa
  `RequestLedger.maintenance()` no startup e a cada 30 s
  (`THALAMUS_MAINTENANCE_INTERVAL_SECONDS`), drenando até 16 linhas expiradas
  por ciclo (`THALAMUS_MAINTENANCE_PURGE_LIMIT`), recuperando leases expirados,
  limpando `shared_slots/shared_conversations` expirados e executando
  `PRAGMA wal_checkpoint(PASSIVE)` após purgas. Log `ledger_maintenance` só
  quando há trabalho; falhas não bloqueiam requests.
- `/readyz` expõe `expired_responses: {count, ciphertext_bytes}` para detectar
  retenção vencida/purge atrasado.
- **Rotação de chaves:** `ResponseVault` aceita chaves anteriores
  (`THALAMUS_RESPONSE_PREVIOUS_KEYS`; no GitOps, `secretKeyRef` opcional
  `previous-key` nos Secrets `mint-response-vault`/`caue-response-vault`).
  Novas respostas usam a chave ativa (`THALAMUS_RESPONSE_KEY`); respostas
  antigas continuam decriptáveis enquanto a chave anterior estiver listada;
  chave errada/ausente nunca gera dispatch novo.
- **Retenção/limites:** retenção máxima 900 s (rejeita >900 no startup),
  12 MiB por resposta, 128 MiB de ciphertext total; não armazenar acima do
  limite (`completed_no_replay`, `response_replay_skipped`).
- **Interrupções abruptas:** WAL/transações preservam respostas concluídas
  (replay após reinício); requests `active` após crash permanecem reservados
  até o lease de 600 s e são reconciliáveis (`outcome_unknown`), sem
  redispatch automático. A redução desse lease/recuperação instantânea entre
  réplicas exige coordenação/fencing em PostgreSQL (ADR-0506).

### Procedimento de rotação de chave (sem indisponibilidade de replay)

1. Gerar nova chave no `pass` (ex.: `rbx/thalamus/mint-response-vault-key-next`).
2. Atualizar o Secret `mint-response-vault` mantendo `key` = chave atual e
   adicionando `previous-key` = chave anterior (ou atualizar o secret com
   `key` nova + `previous-key` antiga no mesmo rollout dos dois pods).
3. Deploy/restart controlado do gateway; verificar `/readyz`
   `response_replay.key_present=true` e um replay de resposta ainda válida
   (janela de 900 s); novas respostas passam a usar a chave nova.
4. Após a janela de retenção (>=900 s) e `expired_responses.count == 0`,
   remover `previous-key` do Secret e da custódia antiga conforme política.

## 4. Recuperação após interrupção abrupta / consistência entre réplicas

- Respostas concluídas + ciphertext estão no SQLite compartilhado do mesmo
  nó; teste real de troca de réplica (processo A despacha/armazena, corte,
  retry vai ao processo B) recuperou replay idêntico com **zero** dispatch em B.
- Crash antes de concluir: transação WAL garante estado `active`/tentativa;
  `recover_expired`/`_recover_row_locked` classifica `not_executed` (sem
  dispatch) ou `outcome_unknown` (dispatch pode ter ocorrido), mantendo
  exposição reservada e bloqueando redispatch; retry após lease expirado é
  terminal/explícito. Limitação atual: lease de 600 s e ausência de fencing
  transacional multi-nó; resolvida pelo alvo PostgreSQL/coordination API.
- Backup/restore: usar SQLite backup API com o gateway ativo para cópia
  consistente (WAL incluído pela API), validar `PRAGMA integrity_check` em
  cópia e guardar fora do PVC; nunca copiar apenas o `.sqlite` sem WAL durante
  escrita. Restaurar apenas com réplicas paradas/após rollback autorizado.

## 5. Comparação arquitetural (resumo; ADR-0506 contém a decisão)

| Opção | Consistência | Disponibilidade | Custo ops | Complexidade | Escala | Veredito |
|---|---|---|---|---|---|---|
| SQLite WAL `local-path` endurecido (atual) | forte local, sem fencing multi-nó | single-node/volume; perda do `tiger` perde estado | baixo | baixa | limitada (1 nó/volume) | interino aceitável com limites/alertas |
| SQLite em RWX/NFS/Ceph/Longhorn | locking/fsync sobre rede não garantido | depende do storage; split-brain | médio/alto | risco alto | limitada | rejeitado para HA |
| PostgreSQL HA + API de coordenação autenticada | transações/row locks/fencing forte | multi-nó com Patroni/etcd, PgBouncer, PITR | médio (nós DB+DCS+ops) | alta (migração/dual-read/API) | alta | **alvo (ADR-0503/0506)** |
| Serviço dedicado de ledger com PostgreSQL por trás | forte (implementa fencing/contrato) | replicado atrás de Service | médio | médio/alto | alta | forma de implementar o alvo sem driver no bridge |
| Object storage (S3/B2/rsync) apenas para blobs cifrados | eventual/objeto, não transacional com ledger | alta | baixo por GB, +latência/dependência | médio | alta | avaliar se ciphertext ativo crescer >>128 MiB; hoje não necessário |

## 5.1 Estratégia de migração e coordenação (2027-01-02)

A estratégia detalhada de migração para PostgreSQL HA (contrato da API,
schema/fencing, dual-read/backfill, cutover Mint→Cauê, rollback e critérios
objetivos de aceitação) está em `THALAMUS-POSTGRES-MIGRATION-PLAN.md`.
Requisitos de N-1/HA PostgreSQL/PgBouncer/PITR foram encaminhados à
Infra-resiliência em `rbx-resilience/docs/experiments/2027-01-02-thalamus-ha-requirements.md`;
nada foi contratado/migrado e a autorização continua pendente.

## 6. Próximos gates (P2/Infra-resiliência)

1. Aprovar/ingerir capacidade N-1 e PostgreSQL HA/DCS/PgBouncer/pgBackRest/PITR
   conforme `THALAMUS-HA-CAPACITY-REQUIREMENTS.md`.
2. Implementar coordination API autenticada + schema PostgreSQL versionado,
   cifrando respostas com AAD `request_id`, expiração/limite transacionais,
   dual-read/backfill do SQLite, reconciliação de contagens/leases e fencing
   monotônico; só então espalhar réplicas entre nós.
3. Adicionar exporter/métricas de tamanho do banco, freelist, WAL, latência
   p95 de transação, purge pendente, leases expirados e saturação de conexões
   PgBouncer; alertas acionáveis.
4. Executar testes controlados de kill de pod/nó, failover DB, partição e
   restauração PITR antes de declarar HA.
