# Thalamus — suporte ao cliente (Codex, OpenCode e Cauê)

**Status:** runbook operacional P5 (2027-01-02). Cobre diagnóstico de
conectividade, autenticação, admissão, quota/budget, provedor, replay e
mensagens acionáveis exibidas por Codex/OpenCode. Sempre preservar tokens,
prompts e respostas fora de logs/tickets; usar `correlation_id` e
`request_id` (hash) para correlacionar.

## 1. Triagem em 60 segundos

1. **Cliente (Codex/OpenCode):** rodar o diagnóstico read-only no computador
   do usuário (não envia inferência; lê configs sem imprimir segredo):

   ```bash
   python3 -B scripts/thalamus-client-doctor.py \
     --token-file ~/.config/rbx-thalamus-desktop/client.token --json
   ```

   Verificar `ok`, `issues` (`critical`/`warning`), `probe` (`/models`) e
   `readyz_probe` (`/readyz`: `ready`, `storage`, `draining`,
   `expired_responses`, `response_replay`). Sem `--token-file`, um
   `auth_required` é esperado no `/models`; com token, deve retornar 200.
2. **Gateway/tenant:** consultar `/readyz` (loopback no pod ou autenticado) e
   `/metrics`; no Prometheus/Grafana `Thalamus — Operações, SLOs e FinOps`
   verificar `thalamus_ready`, `storage_up`, fila/`rejeições`, circuitos,
   erro por `source/phase/reason`, entrega e replay. Nunca colar token em
   comando/log.
3. **Logs:** usar o `correlation_id` retornado no erro (ou `X-Correlation-Id`)
   para filtrar `desktop_ingress` → `conversation_scope` →
   `idempotency_admitted` → `provider_dispatch_recorded` → `attempt_settled` →
   `request_finished` → `response_delivery`/`inference_response`.
   `request_id` é hash; não contém prompt/resposta.
4. **Classificar:** erro local antes de dispatch (`dispatch_occurred=false`)
   não cobra provedor; erro de provedor com `dispatch_occurred=true` pode ter
   custo; `outcome_unknown` **nunca** deve ser reenviado automaticamente.
5. **Escalar:** incidente crítico se `storage=unavailable`, `thalamus_ready=0`
   sustentado, `outcome_unknown` reproduzível, dispatch duplicado ou erro de
   segurança/tenant. Anexar saída redigida do doctor, correlation_id,
   horário UTC e sintoma do cliente.

## 2. Mensagens acionáveis no Codex e OpenCode

O gateway retorna `{"type":"error","error":{reason,code,message,source,phase,
status,retryable,dispatch_occurred,category,retry_after,correlation_id}}`.
Codex CLI mostra aproximadamente `unexpected status <N> Conflict: <message>`;
OpenCode mostra `<message>` (e tenta novamente em quedas de transporte).
As mensagens são curtas e incluem a ação; o cliente deve usar
`retryable`/`Retry-After`/`dispatch_occurred`, não apenas o status HTTP.

| Symptom exibido/observado | Causa provável | Ação acionável |
|---|---|---|
| `401 Authentication required: check the client token/provider auth configuration` | token ausente/inválido, permissão 0644, auth command não configurado | rodar doctor com `--token-file`; conferir `0600` e `auth.command`/OpenCode `{file:...}`; não colar token em chat/log |
| `403 Access denied by Thalamus policy` / `budget_denied` / `institutional_quota_denied` | política/budget/quota do tenant ou modelo | confirmar com o operador o budget/quota do tenant; não há dispatch; não trocar token/tenant |
| `403 exposure_budget_denied` | teto técnico de exposição (`exposure_cap`) atingido | verificar `thalamus_exposure_cap_utilization_ratio` no Grafana e limites do tenant; aguardar reset do período ou ajustar política com governança |
| `429 Thalamus is busy (admission queue full)` / `tenant/user limit` / `deadline` | concorrência/fila local; `dispatch_occurred=false` | aguardar `Retry-After`/alguns segundos e reenviar a **mesma** requisição lógica; reduzir subagentes/turnos paralelos; não abrir nova chave para a mesma requisição |
| `429 Provider rate limit reached...` | rate limit do provedor (`dispatch_occurred=true`) | respeitar `Retry-After`; reenviar com mesma identidade/chave (replay seguro quando já concluída); não paralelizar retries |
| `402 Provider quota or balance is exhausted` | saldo/quota do provedor | operador verificar créditos/credencial; não tentar em loop |
| `503 Provider circuit is temporarily open` | circuit breaker aberto; `dispatch_occurred=false` | aguardar `next_eligible_at`/retry later; verificar painel de circuitos e saúde do provedor |
| `502 Provider outcome is unknown; do not resend automatically` | transporte/timeout após dispatch; `outcome_unknown` | **não reenviar automaticamente**; abrir suporte com `correlation_id`; reconciliar em `THALAMUS-RESPONSE-RECOVERY.md`; nova tentativa só após decisão |
| `409 The original identical request is still running...` | retry chegou durante execução original | aguardar alguns segundos e reenviar a mesma requisição; idempotência/wait evita segundo dispatch |
| `409 The original response is no longer available for replay (expired or evicted)` | resposta expirada (>900 s) ou armazenamento evictado/limite | iniciar nova requisição lógica com **nova** chave; não reutilizar chave antiga |
| `409 This idempotency key was already used for a different payload` | mesma chave com payload diferente (ex.: compactação/edição) | usar nova chave/novo turno lógico; para retry idêntico manter payload e chave |
| `409 Another turn in this conversation is still active` / `coordination_lease_lost` | turno concorrente na mesma conversa/lease | aguardar o turno atual terminar e reenviar; subagentes independentes devem usar escopo próprio |
| `400 Unknown continuation; start a new task/conversation` | continuação após contexto expirado/compactado incompatível | iniciar nova conversa/tarefa no Thalamus; não reenviar payload antigo esperando continuidade |
| `413 Request body exceeds...` / grande contexto | payload grande/compactação ausente | compactar contexto/reduzir ferramentas antes de reenviar; verificar limite do cliente |
| `failed to refresh available models` / 401 em `/models` | cliente faz refresh de catálogo sem token; não há dispatch/custo | cosmético se `/responses` e `/models` autenticado funcionam; confirmar doctor; usar catálogo/config local do cliente; não é cobrança |
| Codex não tenta novamente após queda de stream | `stream_max_retries=0`/`request_max_retries=0` | configurar `1/1` validado no onboarding e reiniciar cliente |
| OpenCode mostra `retrying (attempt 2): ECONNRESET` e depois resposta | retry automático do cliente; replay esperado | se recuperar normalmente sem novo dispatch, ok; se falhar, coletar correlation_id e rodar doctor |

Regras de ouro para suporte:
- Retry de uma requisição lógica deve manter a **mesma** identidade
  (Idempotency-Key ou headers Codex/OpenCode) e o **mesmo** payload canônico.
- `outcome_unknown`/`idempotency_outcome_unknown` nunca são retentados
  automaticamente; exigem reconciliação.
- Erros locais (`dispatch_occurred=false`) não consumiram provedor; não pedir
  reembolso/ajuste de budget por eles.
- `monitored_cost` não é `billed_cost`; não prometer fatura/ROI no suporte
  (ADR-0031).
- Compactação muda o payload: é nova requisição lógica; o retry idêntico do
  payload compactado é que faz replay.
- Em tool loops/subagentes: cada chamada lógica tem escopo/chave própria; não
  reutilizar a chave do turno pai para chamadas distintas.

## 3. Validação efetiva dos clientes atuais (2027-01-02, sem inferência paga)

- **Leandro (Mint loopback):** `thalamus-client-doctor.py --token-file
  ~/.config/rbx-thalamus-desktop/client.token --json` retornou `ok=true`,
  `issues=[]`, `probe.status=200` em `/models` (1 modelo, ~468 ms) e
  `readyz_probe` `ready=true`, `storage=ok`, `draining=false`,
  `expired_responses=0`, replay habilitado/chave presente. Codex config
  `thalamus-auto`, `request_max_retries=1`, `stream_max_retries=1`; OpenCode
  provider `thalamus` com `thalamus-auto` e token file 0600 existente.
  Sem `--token-file`, o probe retorna `auth_required` (401) sem dispatch/custo
  e orienta usar o token — comportamento esperado.
- **Observação de UX:** o app Codex local faz refresh periódico de `/models`
  sem token (`auth_required` a cada ~30 s nos logs do Mint; zero dispatch e
  zero custo). Não bloqueia `/responses` quando autenticado; é candidato a
  ajuste de catálogo/config do cliente ou mensagem mais silenciosa no app,
  não a relaxar auth do gateway.
- **Cauê (produção):** logs recentes do gateway `thalamus-caue` mostram
  requisições entregues `status=200`, `delivery_state=delivered`,
  `queue_wait_ms` ~10–75 ms, usuário `caue:378352043569447020`; `/readyz`
  `ready=true`, `storage=ok`, replay ativo, `expired_responses=0`. A validação
  local do lado do computador de Cauê deve repetir o doctor com o token/JWT
  do perfil; o runbook do cliente Cauê está em `THALAMUS-CLIENT-ONBOARDING.md`.
- **Workstation/bootstrap:** o wrapper opcional `scripts/check-thalamus.sh`
  (repo `rbx-workstation-corbetti`) chama o doctor quando o clone do
  `rbx-infra` está disponível no workspace, sem instalar segredos nem alterar
  configs; pode ser exposto como `thalamus-doctor` no Devbox.

## 4. Evidências e escalonamento

- Doctor JSON (redigido) + saída de `/readyz` (sem token) + `correlation_id`.
- Logs filtrados por correlation_id no pod `mint-deepseek`/`thalamus-caue`
  (containers `bridge`/`gateway`), sem prompts/respostas.
- Para incidente de resposta/entrega: `THALAMUS-RESPONSE-RECOVERY.md`.
- Para storage/SQLite/WAL: `THALAMUS-LEDGER-STORAGE.md`.
- Para FinOps/replay/reconciliação: `THALAMUS-FINOPS-OBSERVABILITY.md`.
- Para SLOs e carga: `THALAMUS-SLIS-SLO-LOAD.md`.
