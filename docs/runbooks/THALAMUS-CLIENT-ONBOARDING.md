# Thalamus — onboarding e operação de clientes reais (P5)

**Status:** guia operacional para clientes atuais (Codex, OpenCode e Cauê) e
pré-requisitos para novos tenants; preserva ADR-0504 (dual-path OpenCode) e o
isolamento/auditoria do Thalamus. Nenhuma sessão é migrada silenciosamente.

## 1. Identidade e caminhos

| Cliente | Entrada | Autenticação | Identidade no ledger/escopo |
|---|---|---|---|
| **Codex** desktop | Mint loopback privado `http://127.0.0.1:18192` (via túnel/serviço privado) | token desktop Mint (`Authorization: Bearer`, arquivo 0600; nunca em config versionada) | `tenant=rbx`, `user=mint-desktop`; thread por `x-codex-turn-metadata` (`thread_id` tem precedência) e chave idempotente `codex-*` |
| **OpenCode** (modo governado) | Mint loopback, provider `thalamus/thalamus-auto` (`POST /responses`) | `{file:~/.config/rbx-thalamus-desktop/client.token}` 0600 | `opencode_session` derivado dos quatro aliases de sessão; mesmo escopo de thread/afinidade |
| **Cauê** (tenant/usuário) | Tailscale/entrada privada Cauê → `POST /responses` | JWT verificado (Zitadel; `sub` e `org/id` viram `user` e `tenant`) | tenant e usuário derivados do JWT; limites/filas/chaves por tenant+usuário; isolamento de itens/respostas entre tenants |

- Tokens de cliente Mint são compartilhados no perfil desktop atual; credencial
  dedicada por OpenCode/tenant é evolução P5. Não usar tokens em argumentos,
  logs, Git ou capturas.
- Codex/OpenCode mantêm rotas diretas apenas como recuperação explícita
  (ADR-0504); nunca há fallback silencioso do caminho governado para provedor
  direto. Seleção é explícita (`thalamus/thalamus-auto` ou provider direto).

## 2. Configuração do Codex (isolada e reproduzível)

Exemplo mínimo de `~/.codex/config.toml` (não colocar chave inline):

```toml
model_provider = "thalamus"
model = "thalamus-auto"
model_reasoning_effort = "low"
web_search = "disabled"

[model_providers.thalamus]
name = "Thalamus"
base_url = "http://127.0.0.1:18192/"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = false
request_max_retries = 1
stream_max_retries = 1
stream_idle_timeout_ms = 300000

[model_providers.thalamus.auth]
command = "/home/psyctl/.local/bin/codex-provider-key"
args = ["thalamus"]
```

- `request_max_retries=1`/`stream_max_retries=1` são o limite validado com o
  gateway (2027-01-02): o retry do Codex reutiliza a mesma identidade canônica
  e recebe replay sem novo dispatch; com `0/0` o Codex não tenta novamente após
  queda de stream. O gateway aguarda até
  `THALAMUS_IDEMPOTENCY_WAIT_SECONDS` (padrão 30 s) quando um retry chega
  enquanto a requisição original ainda está em execução, e nunca redespacha
  resposta concluída ou `outcome_unknown`. Em fluxo com carga, um provedor que
  exceda esse wait devolve 409 `idempotency_request_in_progress` retryable.
- `codex-provider-key` valida permissão 0600 do token e imprime somente via
  stdout não-TTY; nunca logar a saída.
- Para compatibilidade com ferramentas/regras existentes, o modelo virtual
  padrão é `thalamus-auto`; `deepseek-flash` continua aceito como alias
  explícito em `/responses` para diagnósticos controlados.

## 3. Configuração do OpenCode (dual-path)

- Providers diretos (`deepseek`, `openai`, `mistral`) permanecem disponíveis
  para desenvolvimento/recuperação explícita; não remova credenciais existentes.
- Provider governado adicional em `~/.config/opencode/opencode.json`:

```json
{
  "providers": {
    "thalamus": {
      "name": "Thalamus Auto (governado via Mint loopback)",
      "package": "@opencode/ai/providers/openai-compatible/responses",
      "settings": {
        "baseURL": "http://127.0.0.1:18192",
        "apiKey": "{file:~/.config/rbx-thalamus-desktop/client.token}"
      },
      "models": {
        "thalamus-auto": {
          "name": "Thalamus Auto",
          "limit": {"context": 272000, "output": 32768},
          "capabilities": {
            "tools": true,
            "reasoning": {"supported": true, "effort": ["low", "medium", "high"]}
          }
        }
      }
    }
  }
}
```

- Uso explícito: `opencode-cli --standalone run --model thalamus/thalamus-auto --title <titulo> "<prompt>"`.
- OpenCode envia quatro aliases de sessão; eles precisam concordar
  (`x-opencode-session-id`, `x-opencode-session`, `x-session-id`,
  `x-session-affinity`). `traceparent`/`b3` podem rotacionar sem quebrar o
  replay. O caminho direto não é contabilizado no ledger Thalamus; exporte-o
  separadamente com `scripts/export-opencode-client-cost.py`.

## 4. Cauê / múltiplos tenants e usuários

- Cada cliente recebe JWT do emissor Zitadel com `sub` e claim de organização
  (`urn:zitadel:iam:org:id`). O gateway valida assinatura/JWKS e usa
  `tenant`/`user` para filas, escopo de afinidade, chaves de ledger e
  isolamento de itens/respostas; nunca aceitar tenant via header não
  autenticado.
- Limites por tenant/usuário são aplicados na admissão (`THALAMUS_MAX_QUEUE`,
  `THALAMUS_MAX_QUEUED_PER_TENANT`, `THALAMUS_MAX_QUEUED_PER_USER`,
  deadline de 30 s) e o teto de exposição por escopo é aplicado no ledger.
  Budgets institucionais continuam na política/governança, não no cliente.
- Um mesmo `Idempotency-Key` em tenants diferentes é isolado pelo `request_id`
  com hash de tenant/cliente/chave; tokens JWT de um tenant não acessam
  respostas/itens de outro (`cross_tenant_access_denied`).

## 5. Diagnóstico de falhas e recuperação

- Cabeçalhos: envie `X-Correlation-Id` único por requisição; respostas de erro
  trazem `correlation_id`, `reason`, `source`, `phase`, `category`, `status`,
  `retryable`, `dispatch_occurred` e, quando aplicável, `Retry-After`.
- Erros locais pré-dispatch (`source=local`, `dispatch_occurred=false`):
  `local_admission_queue_full`/`tenant_limit`/`user_limit`,
  `local_admission_deadline_exceeded`, `session_reservation_conflict`,
  `client_cancelled`, `local_service_draining`, `gateway_unavailable`
  (policy inacessível), `idempotency_*` — não houve cobrança de provedor.
- Erros de provedor (`dispatch_occurred=true`): distinguir
  `provider_rate_limited`, `provider_quota_exhausted`, `circuit_open`
  (`dispatch_occurred=false`), `provider_outcome_unknown` (não reenviar
  automaticamente) e `provider_auth_rejected`/`provider_invalid_request`.
- `outcome_unknown`/`idempotency_outcome_unknown`: não redespachar; reconciliar
  com evidência do provedor/fatura usando o procedimento em
  `THALAMUS-RESPONSE-RECOVERY.md`.
- `/readyz` (autenticado fora do loopback): `ready`, `draining`, `storage`,
  `coordination`, `requests`, `delivery_states`, `exposure_micros`,
  `unresolved_requests`, `response_replay` (sem segredo).
- Recuperação de resposta: cliente reenvia a mesma requisição lógica (mesma
  `Idempotency-Key` ou mesmos metadados Codex/OpenCode) dentro de 15 min;
  `X-Idempotency-Replayed: true` e `dispatch_occurred=false` confirmam replay.
- Lista de verificação de incidente: `X-Correlation-Id` → logs
  `desktop_ingress`/`conversation_scope`/`idempotency_admitted`/
  `provider_dispatch_recorded`/`attempt_settled`/`request_finished`/
  `response_delivery`; nunca registrar prompt/token.

## 5.1 Diagnóstico automatizado (P5)

`scripts/thalamus-client-doctor.py` lê `~/.codex/config.toml` e
`~/.config/opencode/opencode.json` sem imprimir token/argumentos de auth,
valida provider/baseURL, retries do Codex (`request_max_retries=1`,
`stream_max_retries=1`), referência de token OpenCode (`provider`/`options` e
`providers`/`settings`), permissões 0600 e, opcionalmente, faz um `GET /models`
read-only (sem inferência/custo) classificando auth (401/403), path, overload,
5xx, timeout, DNS ou conexão recusada com recomendação acionável:

```bash
python3 -B scripts/thalamus-client-doctor.py --json --no-probe
python3 -B scripts/thalamus-client-doctor.py --token-file ~/.config/rbx-thalamus-desktop/client.token --json
```

Saída JSON inclui `codex`, `opencode`, `probe` (`/models`), `readyz_probe`
(`/readyz`: ready/storage/draining/replay/expired), `issues` com severidade
(`critical`/`warning`/`info`), `ok`, `critical_count` e `warning_count`; exit
1 quando há `critical`. Nunca usar para testar credenciais em logs; o token é
lido apenas do arquivo privado e enviado ao endpoint configurado. O guia de
suporte por sintoma/mensagem acionável está em `THALAMUS-CLIENT-SUPPORT.md`.

## 6. Testes de aceitação representativos

Antes de declarar um cliente/tenant pronto:

1. `/models` autenticado responde 200; token inválido/sem bearer retorna 401
   sem dispatch.
2. Requisição `thalamus-auto` real mínima (ou harness local simulado) retorna
   200; verificar `classifier` Mistral → execução e custo monitorado no ledger;
   confirmar que não houve chamada direta ao provedor no cliente.
3. Retry byte-idêntico/retomada com mesma identidade retorna replay 200
   idêntico, `X-Idempotency-Replayed: true`, zero novo dispatch; payload
   diferente com mesma chave retorna 409 `idempotency_key_conflict`.
4. Sessões concorrentes independentes e pai/filho (Codex) e sessões
   OpenCode/Mint concorrentes não geram 429 indevido; mesma conversa
   serializa; múltiplos tenants/usuários Cauê ficam isolados.
5. Compactação/turno novo sob os mesmos headers de sessão gera nova identidade
   lógica; retry idêntico do payload compactado faz replay.
6. Cancelamento antes do dispatch/policy retorna 499/erro local sem custo nem
   dispatch; `outcome_unknown` nunca gera segundo dispatch automático.

Evidência de referência em `THALAMUS-RESPONSE-RECOVERY.md` e
`THALAMUS-SESSION-RESERVATION-INCIDENT-2027-01-01.md`.
