# Thalamus — recuperação de respostas e continuidade de inferências (P1)

**Status:** implementado, validado e **ativado em produção em 2027-01-02**
(revisão `f9e67c2`) com replay criptografado de retenção 900 s e limite de
armazenamento 128 MiB; Mint e Cauê usam Secrets dedicados por perfil
provisionados a partir do `pass` (valores nunca versionados). As validações
locais abaixo não usaram inferência paga; o smoke real em produção está
registrado na seção 4.

Referências: `rbx-governance/docs/adr/ADR-0031-ai-finops-and-inference-resilience.md`
(seção “Desktop response delivery and recovery”, PR #115) e
`infra/llm-gateway/desktop-router/README.md`.

## 1. Incidente de referência

Em 2027-01-01 18:36:35 BRT o Codex perdeu a conexão durante compactação; o
DeepSeek concluiu a inferência às 18:36:43 com custo monitorado de
US$ 0,003734 (3.734 micros), mas a resposta não foi entregue nem retida
(`completed_no_replay`). O contrato implementado separa:

- `completed_at`/estado do provedor (inferência concluída);
- `delivered_at`/`delivery_state` (resposta efetivamente escrita ao cliente);
- retry lógico pela identidade estável da requisição, sem novo dispatch.

## 2. Contrato de identificação de requisições

- **Idempotency-Key** explícita (8–200 caracteres) é autoritativa e ligada ao
  fingerprint canônico de path + corpo JSON; payload diferente => HTTP 409
  `idempotency_key_conflict`.
- **Codex:** identidade derivada de `x-codex-turn-metadata`
  (`installation_id`, `thread_id`, `turn_id`, `request_kind`) + path +
  fingerprint do corpo. `x-codex-turn-metadata` tem precedência também para o
  escopo de conversa (`thread_id`/`conversation_id`/`session_id`), até 8192
  bytes. Retry idêntico reusa a chave; novo payload no mesmo thread/turn
  (loop de ferramenta ou compactação) gera nova chave; retry idêntico do
  payload compactado reusa a chave compactada.
- **OpenCode 2.6.7:** identidade derivada dos aliases de sessão
  (`x-opencode-session-id`, `x-opencode-session`, `x-session-id`,
  `x-session-affinity`) + path + fingerprint. Os quatro aliases devem ser
  iguais quando presentes; conflito => HTTP 400 `invalid_request`. Headers de
  tracing rotativos (`traceparent`/`b3`) não entram na chave.
- Requisições sem chave explícita nem metadados válidos permanecem ephemeral e
  não criam linha de ledger.
- **Contrato validado:** o Codex foi validado com
  `request_max_retries=1`/`stream_max_retries=1` (replay sem novo dispatch);
  OpenCode faz retry automático; o gateway nunca redespacha automaticamente
  requisições com desfecho desconhecido e a finalização de exceção com falha
  de storage é adiada/retentada pela manutenção sem redispatch.

## 3. Implementação P1

- Replay criptografado AES-256-GCM (EVP/OpenSSL, nonce 96-bit, tag 128-bit,
  AAD = `request_id` que inclui tenant/cliente/chave) com retenção padrão e
  teto inicial de **900 s (15 min)**; retenção acima de 900 s é rejeitada no
  startup. Limites: 12 MiB por resposta; limite total de ciphertext armazenado
  `THALAMUS_RESPONSE_STORE_LIMIT_BYTES` (padrão 128 MiB); excesso vira
  `completed_no_replay` com evento `response_replay_skipped` sem evictar outra
  resposta.
- Replay habilitado somente com `THALAMUS_RESPONSE_REPLAY=1` **e**
  `THALAMUS_RESPONSE_KEY` (>= 16 bytes; 64 hex recomendado). Replay devolve
  status/kinds/corpo idênticos, `X-Idempotency-Replayed: true` e
  `dispatch_occurred: false`, sem admissão nem chamada a policy/classificador/
  provedor.
- Resposta concluída mas não entregue (cliente desconectou depois do dispatch)
  fica armazenada antes da escrita HTTP; reconexão com a mesma identidade
  recebe replay idêntico sem segundo dispatch. Resposta expirada/corrompida/
  indisponível => 409 `idempotency_response_unavailable` sem redispatch.
- Cancelamento: verificado antes da reserva, durante esperas, imediatamente
  antes da policy de dispatch e novamente após a autorização da policy,
  imediatamente antes do provedor. Cancelamento antes do provedor libera a
  tentativa como `not_dispatched/not_executed`, não envenena o circuit breaker
  e não reserva exposição financeira efetiva.
- Entrega separada da conclusão: colunas `delivered_at`, `delivery_state`
  (`not_delivered`/`delivered`/`interrupted`/`not_applicable`/`unknown`) e
  `delivery_attempts`; `/readyz` expõe `delivery_states`; evento
  `response_delivery` registra tentativa entregue/interrompida e replay, sem
  conteúdo.
- Migração aditiva automática (`ALTER TABLE`) para bancos existentes.
- Reconciliação de `outcome_unknown`/`not_executed`/`rejected` via
  `RequestLedger.reconcile` (ver seção 6).

## 4. Evidência de validação (2027-01-02, sem gasto)

### Suíte automatizada

`cd infra/llm-gateway/desktop-router && python3 -B -m unittest test_router
test_request_ledger test_p2_failover test_gitops_render_sync
test_gitops_policy_probes test_rollout_check` — **109 testes OK**.

Novos testes relevantes:

- identidade OpenCode com aliases consistentes/conflitantes e headers de
  tracing rotativos;
- identidade Codex com payload compactado distinto e retry idempotente;
- `test_delivery_state_is_separate_from_provider_completion_and_migrates`;
- `test_response_store_limit_fails_closed_without_redispatch`;
- `test_rendered_disconnect_after_dispatch_replays_without_second_dispatch`
  (Mint e Cauê, socket fechado após dispatch, replay 200 idêntico, 1 dispatch);
- `test_rendered_replay_survives_gateway_restart_and_expires_without_dispatch`
  (replay após reinício de gateway; expiração retorna 409 sem dispatch);
- `test_rendered_caue_multi_tenant_concurrent_identity_isolation` (dois
  tenants/usuários concorrentes com mesma Idempotency-Key e mesma sessão:
  ambos 200, request IDs distintos, ledger isolado por tenant);
- `test_rendered_cancel_after_policy_authorization_never_dispatches`;
- `test_cross_replica_immediate_busy_does_not_self_deadlock_waiter`;
- `test_heartbeat_does_not_renew_untracked_orphan_leases`.

### Clientes reais em gateway renderizado local (provedor/policy simulados)

- **Codex CLI 0.177.1** (`/home/psyctl/.local/bin/codex`, `CODEX_HOME`
  isolado, modelo `deepseek-flash`, gateway Mint renderizado em
  `127.0.0.1:18080/18081`, provedor SSE local): sessões independentes,
  `codex exec fork` (filho real de thread), duas sessões Codex + duas sessões
  **OpenCode CLI 2.6.7** (`/usr/share/opencode/opencode-cli --standalone run`)
  simultâneas: 4/4 clientes rc=0, 14 dispatches/14 entregas no ledger, 0
  rejeições, 0 duplicatas.
- Com replay habilitado (`THALAMUS_RESPONSE_REPLAY=1`,
  chave local de teste, retenção 900 s): um pedido Codex e um pedido OpenCode
  produziram 2/2 `completed` e `delivery_states.delivered=2`. Reenvio
  byte-idêntico dos corpos/headers capturados de ambos os clientes retornou
  HTTP 200 `X-Idempotency-Replayed: true`, SSE idêntico e
  `provider_dispatch_recorded` permaneceu **2** (zero dispatch novo);
  `response_delivery` registrou `replayed: true`.
- **Replay ativo em produção (revisão `f9e67c2`, 2027-01-02):** Mint e Cauê
  reportam `/readyz` com `response_replay.enabled=true`,
  `key_present=true`, `retention_seconds=900.0` e
  `store_limit_bytes=134217728`. Com `Idempotency-Key:
  replay-prod-20270102-0001`, um pedido interrompido pelo cliente antes do
  dispatch foi registrado como `not_executed`/499 sem custo; o retry reutilizou
  a mesma identidade, despachou uma única vez e armazenou a resposta
  criptografada (`response_stored=1`, DeepSeek Flash, custo monitorado 632
  micros). Um terceiro envio idêntico retornou HTTP 200 com
  `X-Idempotency-Replayed: true`, corpo idêntico byte a byte,
  `dispatch_occurred=false` e `delivery_attempts=2`, sem novo dispatch.
- **Incidente de purge após ativação (2027-01-02):** após ~15 min de retenção,
  `_purge_locked` tentou limpar 18 respostas expiradas (~35 MiB de ciphertext)
  em um único `UPDATE` em modo WAL e retornou `sqlite3.OperationalError: disk
  I/O error`; como o purge rodava dentro de `begin`, novos requests `/responses`
  passaram a retornar HTTP 503 `gateway_unavailable` sem dispatch. O purge foi
  corrigido para lotes limitados em transações isoladas, com falha registrada
  em `response_purge_failed` e sem bloquear o ledger (linha expirada continua
  explicitamente não-replayable por `response_expires <= now`). A produção foi
  recuperada com purge individual das linhas expiradas; teste de regressão
  cobre lote limitado, reuso terminal e falha de I/O simulada.
- **Recorrência P0 de lock SQLite (2027-01-02 ~18:17 UTC):** respostas
  grandes (~2,2 MiB) cifradas/gravadas dentro de `BEGIN IMMEDIATE` + purge de
  BLOBs no caminho de request + leituras de métricas usando writer lock, sob
  saturação de CPU/IO do `tiger`, excederam o `busy_timeout=5 s` e causaram
  `OperationalError` em `response_purge_failed`/`finish_exception`, 503
  `gateway_unavailable` pré-dispatch (`dispatch_occurred=false`) e request
  `eabb...` preso em `active` até o lease de 600 s. Correção: cifragem fora
  da transação; replay/expiração/`in_progress`/métricas/lookup/coordenação em
  transações WAL somente leitura; purge de ciphertext apenas na manutenção
  periódica; `busy_timeout` configurável (padrão 15000 ms); `finish_exception`
  adiado e redrenado pela manutenção (sem redispatch; resolveu `not_executed`
  sem aguardar o lease). Detalhes/evidências em
  `THALAMUS-LEDGER-STORAGE.md` §1.1 e ADR-0506; testes de regressão cobrem os
  cenários e a continuidade de replay/entrega sob lock.
- Compactação: contrato exercitado com payload compactado distinto sob os
  mesmos headers de thread/sessão (nova chave, novo dispatch) e retry
  idêntico do payload compactado (mesma chave/replay); comportamento é o
  mesmo para Codex e OpenCode.

### Continuidade com clientes reais (2027-01-02, gateway renderizado + falhas injetadas)

Falhas controladas por proxy TCP (corte antes/durante/depois do dispatch) e
harness local com provider/policy simulados; nenhuma inferência paga usada:

| Cenário | Codex CLI 0.177.1 | OpenCode CLI 2.6.7 | Resultado no ledger |
|---|---|---|---|
| `stream_max_retries=0`/`request_max_retries=0` + queda parcial do SSE | **não tenta novamente**; `ERROR: stream disconnected...` (limitação de configuração do cliente) | tenta automaticamente | 1 dispatch, resposta armazenada; cliente falha sem replay |
| `request_max_retries=1`/`stream_max_retries=1` + queda parcial após dispatch | `Reconnecting... 1/1`; mesma chave idempotente (JSON pode reordenar; fingerprint canônico igual); recebe replay | retry automático `attempt 2`; corpo byte-idêntico; recebe replay | 1 dispatch, 1 replay, 0 dispatch novo |
| Queda durante dispatch (provider ainda executando, retry chega antes de terminar) | antes do fix: 409 `idempotency_request_in_progress` e falha; depois do wait de 30 s: espera e recebe replay | antes do fix: mesmo 409; depois do wait: replay | 1 dispatch, replay após conclusão |
| Queda antes do dispatch (durante policy/cancelamento) | request original 499 `client_cancelled`/`not_executed`; retry com a mesma chave espera e executa uma vez | mesmo comportamento esperado | 0 dispatch no original + 1 dispatch no retry |
| Troca de réplica (processo A despacha/armazena; corte; retry vai ao processo B usando o mesmo SQLite/chave) | recebe `REPLICAA` via replay de B; B não chama provider | idem | 1 dispatch em A, 0 dispatch em B |
| Reinício de gateway após resposta armazenada | coberto por teste renderizado de restart + assinatura SQLite | idem | replay idêntico sem dispatch |

**Limitações e correções sustentáveis identificadas:**
1. O Codex só recupera automaticamente se `stream_max_retries >= 1` (e
   `request_max_retries >= 1` para falhas iniciais); a configuração operacional
   anterior com `0/0` impedia o cliente de aproveitar o replay. A configuração
   recomendada/validada é `request_max_retries=1`, `stream_max_retries=1`
   (limite conservador e idempotente).
2. Retry imediato enquanto a mesma requisição ainda executa recebia 409
   `idempotency_request_in_progress`; adicionado
   `THALAMUS_IDEMPOTENCY_WAIT_SECONDS` (padrão 30 s) em `RequestLedger.begin`,
   antes de admissão/locks, para aguardar conclusão e devolver replay (ou
   reivindicar com segurança após cancelamento pré-dispatch).
3. Replay reinicia o stream SSE do início; se o cliente já tiver exibido
   deltas parciais antes da queda, o cliente deve descartar o buffer parcial
   (não há retomada por `Last-Event-ID`/offset neste protocolo). Codex/OpenCode
   testados recuperaram exibindo a resposta completa sem duplicação visível
   nos cenários de corte antes de `output_text.delta`; retomada mid-delta é
   limitação documentada para evolução futura.
4. OpenCode já tenta novamente sozinho em `ECONNRESET`; não requer opção de
   retry adicional, mas depende do mesmo contrato de identidade (aliases de
   sessão + payload canônico).
5. O harness local mostrou que o refresh de `/models` do Codex emite erro
   cosmético quando o mock não implementa o catálogo completo; não afeta
   `/responses` supervisionado.

### Produção

- Rollout P0 do PR #510 validado: Mint 2/2 e Cauê 1/1 Ready, endpoints ativos,
  ArgoCD `llm-gateway` e `thalamus` `Synced/Healthy` na revisão `1bf828e`.
- Sondas de rejeição local pré-dispatch (`unknown_continuation`, HTTP 403,
  `dispatch_occurred=false`, sem custo) com header externo `session-id`
  compartilhado e metadados Codex distintos confirmaram escopos separados:
  thread pai `scope_hash=acb6df5d...`, thread filha `scope_hash=64d60e5b...`;
  mesmo thread em outro turno repetiu `acb6df5d...`. O log
  `conversation_scope` novo está ativo sem registrar ID de thread nem
  conteúdo.
- **Rollout do código P1 (PR #511, revisão `57be095`, 2027-01-02):** Mint 2/2
  e Cauê 1/1 Ready, endpoints ativos, migração aditiva do SQLite aplicada,
  ArgoCD `llm-gateway` `Synced/Healthy`; replay permaneceu desligado
  (`completed_no_replay`, sem chave montada). `/readyz` passou a expor
  `delivery_states` (`unknown=700` histórico no Mint, `unknown=45` no Cauê;
  após o smoke, `delivered=2`).
- **Smoke real concorrente em produção (2027-01-02):** Codex CLI 0.177.1 e
  OpenCode CLI 2.6.7, em perfis temporários isolados, enviaram
  `thalamus-auto` simultaneamente via Mint loopback e retornaram `OK` (HTTP
  200). Request IDs `b9056160...` (`codex_turn_metadata`) e `c4cb644a...`
  (`opencode_session`); cada um teve classificador Mistral e execução
  Luna com provider status 200, `response_delivery` `delivered=true`, sem
  retry/duplicata. Exposição monitorada aumentou **1.993 micros**
  (US$ 0,001993 de custo monitorado; não é custo faturado).

## 5. Ativação em produção (executada em 2027-01-02)

A ativação foi aprovada pelo operador e executada com as chaves dedicadas por
perfil (`rbx/thalamus/mint-response-vault-key` e
`rbx/thalamus/caue-response-vault-key` no `pass`, Secrets
`mint-response-vault`/`caue-response-vault` no namespace `llm-gateway`),
retenção 900 s e limite de 128 MiB. Procedimento aplicado (referência para
rotação/recuperação):

1. Gerar as chaves dedicadas por perfil no `pass` sem imprimir os valores
   (`mint-response-vault-key` e `caue-response-vault-key`), com custódia/backup
   aprovados e sem reutilizar outras chaves:
   `python3 -c 'import secrets; print(secrets.token_hex(32))' | pass insert -m rbx/thalamus/mint-response-vault-key`
   e o equivalente para `caue-response-vault-key`.
2. Criar os Secrets Kubernetes (sem gravar valores em arquivo/Git):
   `kubectl -n llm-gateway create secret generic mint-response-vault --from-literal=key="$(pass show rbx/thalamus/mint-response-vault-key | tr -d '\n')"`
   e `caue-response-vault` com `caue-response-vault-key`, com anotação de
   rotação/custódia. Não expor valores em logs.
3. Os Deployments `mint-deepseek` e `thalamus-caue` já declaram no GitOps
   `THALAMUS_RESPONSE_KEY` por `secretKeyRef` (`mint-response-vault/key` e
   `caue-response-vault/key`), `THALAMUS_RESPONSE_REPLAY=1`,
   `THALAMUS_RESPONSE_RETENTION_SECONDS=900` e
   `THALAMUS_RESPONSE_STORE_LIMIT_BYTES=134217728`; os Secrets precisam existir
   antes do rollout. Fazer backup do SQLite e aplicar um gateway por vez.
   Validar `/readyz` (`storage: ok`, `delivery_states`, `response_replay` com
   `enabled=true`, `key_present=true`, retenção 900 e limite 128 MiB) e um
   pedido sintético/replay idêntico sem novo dispatch.
4. Rollback: remover as variáveis/secrets e reiniciar; respostas já
   armazenadas expiram por retenção e chave ausente/errada nunca gera novo
   dispatch (vira `completed_no_replay`/replay indisponível).
5. Rotação de chave (sem indisponibilidade de replay): adicionar a chave
   anterior em `previous-key` (Secret) / `THALAMUS_RESPONSE_PREVIOUS_KEYS`
   mantendo `key` como a chave ativa durante o rollout; após a janela de
   retenção (>= 900 s) e `expired_responses.count == 0` no `/readyz`, remover
   `previous-key`. Detalhes, WAL/checkpoint, backup/restore e limites em
   `THALAMUS-LEDGER-STORAGE.md` e ADR-0506.

## 6. Diagnóstico e reconciliação de desfecho desconhecido

Leitura (sem mutação; substituir o pod/profile conforme necessário):

```bash
kubectl -n llm-gateway exec -i deploy/mint-deepseek -c bridge -- python3 - <<'PY'
import json, runpy
ns = runpy.run_path('/opt/mint/gateway.py', run_name='ledger_admin')
ledger = ns['IDEMPOTENCY']
print(json.dumps(ledger.snapshot(), sort_keys=True))
# print(json.dumps(ledger.lookup('<request_id>'), indent=2, sort_keys=True))
PY
```

Reconciliação (somente após revisar a evidência do provedor/fatura; nunca usar
`not_executed` se houver tentativa liquidada faturável — o método recusa):

```bash
kubectl -n llm-gateway exec -i deploy/mint-deepseek -c bridge -- python3 - <<'PY'
import json, runpy
ns = runpy.run_path('/opt/mint/gateway.py', run_name='ledger_admin')
ledger = ns['IDEMPOTENCY']
# decisões: not_executed | unavailable | billed (exige billed_micros)
print(ledger.reconcile('<request_id>', 'unavailable',
                       reason='operator reviewed provider evidence'))
PY
```

Para Cauê use `/app/gateway.py` e `deploy/thalamus-caue -c gateway`.
Estados `outcome_unknown`/`reconciled_unavailable` mantêm a exposição
conservadora reservada; `not_executed` só libera sem tentativa faturável.

## 7. Lacunas residuais

- Ativação em produção do replay permanece pendente de aprovação de chave/
  retenção; o código e o runbook estão prontos.
- Isolamento de chave por tenant é lógico (request_id/AAD inclui tenant e
  cliente; escopo de chave do ledger inclui tenant), não uma chave física
  separada por tenant; rotação multi-chave e KMS dedicado ficam para evolução
  futura.
- Recuperação de requisição `active` após queda abrupta aguarda o lease de
  600 s ou reconciliação; resposta concluída sobrevive a reinício via replay.
- Retries automáticos de cliente continuam desligados até validação em
  produção do contrato de identidade.
