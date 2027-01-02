# Incidente P0 — HTTP 429 `session_reservation_conflict` no Mint (2027-01-01 22:55 UTC)

**Status:** investigação concluída; correção de código preparada e rollout
controlado documentado abaixo. Nenhuma inferência paga de validação foi
executada para o diagnóstico.

## 1. Resumo executivo

- **Correlation ID:** `2353e6cb082edbac646c0ea2c53c0a98`
- **Request ID:** `191948038239e9c6f0d034a5ee0b2bd3e0abf48b7b51e50b1ec6ac6f8f6728d7`
- **Horário do erro no Codex:** 2027-01-01 19:55:16 BRT (22:55:16 UTC)
- **Resposta:** HTTP 429, `source: local`, `reason:
  session_reservation_conflict`, `phase: reservation`, `wait_ms:
  30000.478`, `dispatch_occurred: false`
- **Resultado no ledger:** `state=not_executed`, `dispatch_started=0`, sem
  tentativas (`request_attempts` vazio), exposição financeira reservada 0,
  nenhum dispatch ao provedor.

Houve **dois fatores combinados**:

1. **Precedência de headers (corrigida no PR #509):** o `desktop_thread`
   antigo priorizava headers genéricos de sessão (`session_id`/`session-id`)
   antes de `x-codex-turn-metadata`. No Codex, a thread filha herda o header
   externo da thread pai; assim pai e subagente passaram a disputar a mesma
   reserva de conversa, embora fossem threads distintas.
2. **Autodeadlock no caminho de falha de `reserve_scope`:** a PR #509 isolou
   as conversas, mas não corrigiu o fato de a tentativa imediata malsucedida
   manter `self.active` (lock local) até o final do `ExitStack` do request.
   O request em espera via seu próprio escopo ainda ocupado e só saía no
   deadline de 30 s, mesmo depois de a thread filha liberar o lock remoto.
   Sem esse segundo defeito, a espera teria terminado em ~9 s e o request
   teria sido admitido.

## 2. Evidência da linha do tempo

Logs do Mint (pod `mint-deepseek-769c495dd9-wnqmh`) e ledger SQLite:

| Horário UTC | Evento |
|---|---|
| 22:54:25.163 | Codex cria a thread filha `01a2d376-2588-7d40-b053-a1a9fe02a955` (Copernicus), derivada da thread pai `01a2c6af-9586-70a3-b43d-57d01f8dc590` |
| 22:54:41.525 | Codex inicia novo turno da thread filha |
| 22:54:42.756 | Ingress da requisição filha `1c098ad334c79d1bcdae00c7c623f579` no Mint |
| 22:54:44.455 | Filha admitida no ledger (`request_id=556adfceeb11358c7a2b2855d8f310aec3a9c0cca38a4c25b87cc7c564841dd3`) no pod `4fbww` |
| 22:54:45.661 | Ingress da requisição pai `2353e6cb...` no pod `wnqmh` |
| 22:54:46.555 | Pai admite no ledger (`request_id=191948...`, `source=codex_turn_metadata`) |
| 22:54:46.666 | Pai entra na fila de reserva: `admission_queued`, `state=reservation`, `queue_depth=1`, `active=0` |
| 22:54:54.566 | Filha termina a requisição e libera a reserva compartilhada |
| 22:55:16.669 | Pai é rejeitado após 30.000478 s: `session_reservation_conflict`, `dispatch_occurred=false` |
| 22:55:16.963 | Ledger registra `request_finished` com `state=not_executed`, `status=429` |

A linha do `request_ledger` do incidente confirma `state=not_executed`,
`final_reason=session_reservation_conflict`, `dispatch_started=0`,
`response_stored=0`; não há linha em `request_attempts` (nunca houve
reserva de tentativa nem chamada de provedor).

O log do cliente Codex (`~/.codex/logs_2.sqlite`) confirma que o 429 de
`22:55:16` foi para a thread pai `01a2c6af-9586-...`, turno
`01a2d375-ea94-...`, enquanto a requisição filha `1c098ad3...` recebeu 200.

## 3. Causa raiz detalhada

- `desktop_thread` (cópia em `router.py`, `mint-baseline.py` e
  `caue-baseline.py`) consultava `session_id`, `session-id`,
  `x-opencode-session-id`, ... antes de `x-codex-turn-metadata`. O Codex
  envia o header externo da conversa pai também para a thread filha; portanto
  `conversation_scope` colidia pai e filho na mesma chave `thread:<sessão>`.
- Em `RouteState.reserve_scope`, a tentativa `immediate=True` que falhava
  **dentro** do bloco `try` (flock ou lease compartilhado de outra réplica)
  fazia `yield LockResult(False, 'busy')` sem executar o `finally` que remove
  `scoped` de `self.active`. O `_mediate_core` mantinha esse context manager
  no seu `ExitStack` até o fim do request. Ao entrar no caminho de espera
  não imediato, o próprio request via `scoped in self.active` e ficava
  bloqueado no `Condition` local até o deadline, sem perceber que o lock
  remoto já tinha sido liberado.
- Isso explica o `wait_ms` de exatamente 30 s, o `queue_depth=1`, o
  `active=0` de slots de execução e a ausência de dispatch: não era apenas
  contenção legítima da conversa; era um lease local órfão do próprio request.

## 4. Correções

- **PR #509 (já mergeado):** `x-codex-turn-metadata` tem precedência sobre
  headers genéricos em `desktop_thread`; testes de regressão para pai/filho
  e fallback de headers.
- **Correção complementar (este PR):**
  - `reserve_scope` libera o lock local e fecha o descritor **antes** de
    devolver `LockResult(False, ...)`, sem depender do finalizador do
    generator; evita o autodeadlock e o vazamento de descritores.
  - `SharedCoordination` rastreia os tokens vivos por processo e o heartbeat
    renova apenas tokens rastreados; leases órfãos não são renovados para
    sempre e expiram pelo TTL (30 s).
  - `desktop_thread` aceita metadados de até 8192 bytes (mesmo limite do
    ledger), inclui `x-session-affinity` no fallback OpenCode e mantém a
    validação de formato.
  - Auditoria `conversation_scope` registra apenas `scope_kind` e hash do
    escopo (sem ID de thread, headers ou conteúdo) para diagnóstico futuro.
  - Verificação de desconexão do cliente também é feita imediatamente antes
    do dispatch ao provedor, inclusive após a autorização da policy; um
    cliente que sai durante a policy não gera chamada paga.

## 5. Validação offline

- `python3 -B -m unittest test_router test_request_ledger test_p2_failover
  test_gitops_render_sync test_gitops_policy_probes test_rollout_check` —
  98 testes passam (inclui regressão específica de contenção entre réplicas
  sem autodeadlock, pai/filho/múltiplos subagentes, OpenCode, cancelamento
  após autorização da policy, replay criptografado e heartbeat sem lease
  órfão).
- Testes de regressão adicionados:
  - `test_cross_replica_immediate_busy_does_not_self_deadlock_waiter`
  - `test_heartbeat_does_not_renew_untracked_orphan_leases`
  - `test_rendered_cancel_after_policy_authorization_never_dispatches`
  - expansão de `test_desktop_correlation_variants` para múltiplos filhos e
    `x-session-affinity`.

## 6. Rollout e rollback (produção)

Pré-requisitos: backup dos Deployments, ConfigMaps e do SQLite de afinidade
antes do rollout; Renderizar os dois perfis com `render.py`; executar o
preflight `rollout_check.py preflight mint|caue`; não habilitar replay nem
mudar retries de cliente neste rollout.

1. Mergear o PR no `main` após CI verde.
2. Sincronizar o Application ArgoCD `llm-gateway` (manual sync, sem prune) ou
   aplicar o kustomize do `main`, mantendo os labels
   `argocd.argoproj.io/instance=llm-gateway` para permanecer `Synced`.
3. Rollout de Mint (`RollingUpdate maxUnavailable:0`) e Cauê (`Recreate`) deve
   usar os novos ConfigMaps hasheados; confirmar 2/2 e 1/1 Ready, probes TCP,
   endpoints ativos e 0 restarts.
4. Validar com correlação: `conversation_scope` presente, `admission_rejected`
   sem dispatch, `idempotency_admitted` e `/readyz` com `storage: ok`,
   `coordination.active_conversations: 0` ocioso e `unresolved_requests: 0`.
5. Rollback: restaurar ConfigMaps/Deployments do backup e reiniciar; o banco
   SQLite não requer migração destrutiva (tabelas aditivas/leitura
   compatível).

## 6.1 Resultado do rollout (2027-01-02)

- PR #509 e PR #510 mergeados; código `57be095` (P1 #511 inclui o mesmo
  contrato de identidade/cancelamento) aplicado em Mint/Cauê via ConfigMaps
  hasheados e Deployments; Mint 2/2 e Cauê 1/1 Ready, 0 restarts, endpoints
  ativos; ArgoCD `llm-gateway` e `thalamus` `Synced/Healthy`.
- A validação em produção com headers sintéticos mistos (mesmo `session-id`
  externo, threads distintas em `x-codex-turn-metadata`) confirmou escopos
  separados no log `conversation_scope` (`acb6df5d...` pai vs `64d60e5b...`
  filha; mesmo pai em outro turno repetiu `acb6df5d...`), HTTP 403
  `unknown_continuation` local, `dispatch_occurred=false` e exposição zero.
- Concorrência com clientes reais foi validada localmente no gateway
  renderizado com provedor/policy simulados (Codex CLI 0.177.1 incluindo
  `exec fork`, OpenCode CLI 2.6.7; 4 clientes simultâneos, 14 dispatches/14
  entregas, 0 rejeições/duplicatas) e com smoke real concorrente mínimo em
  produção (2 requisições, custo monitorado US$ 0,001993). Ver
  `THALAMUS-RESPONSE-RECOVERY.md` para a matriz P1.

## 7. Riscos residuais

- A coordenação de conversa ainda é local ao escopo do processo + SQLite
  compartilhado no mesmo nó/PVC; justiça entre réplicas em espera continua
  limitada pelo deadline de 30 s (P2/HA).
- Cauê continua com réplica única e estratégia `Recreate`; janela de rollout
  permanece até o gate de capacidade N-1.
- Mint mantém identidade desktop compartilhada (`rbx/mint-desktop`) até a
  provisão de credenciais dedicadas por usuário/tenant (P5); isolamento
  multi-tenant é exercitado pelo Cauê JWT e pelos testes renderizados.
