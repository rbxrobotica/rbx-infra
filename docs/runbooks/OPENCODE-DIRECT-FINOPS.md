# OpenCode direto — exportação FinOps para conciliação (ADR-0031/0504)

**Status:** exportação local read-only implementada; **sem** acesso a
faturamento de provedor, sem classificação como `billed_cost` e sem execução
de campanha paga.

## Escopo

O OpenCode pode continuar usando os providers diretos
(`deepseek/deepseek-flash`, `openai/gpt-6-luna`, `mistral/mistral-5-nano`)
como caminho independente de desenvolvimento, manutenção e recuperação do
Thalamus. Esse caminho **não passa pelo gateway governado**; portanto o custo
e os tokens gravados pelo cliente em `~/.local/share/opencode/opencode.db`
(`session_v2.cost`, `tokens_*`) são evidência **reportada pelo cliente**, não
observação do proxy nem faturamento do provedor.

## Exportação

```bash
python3 -B scripts/export-opencode-client-cost.py \
  --db ~/.local/share/opencode/opencode.db \
  --output /tmp/opencode-client-cost.json
```

- O SQLite é aberto com `mode=ro`; nenhuma escrita é feita no banco do
  OpenCode.
- O JSON usa `schema = rbx.finops.opencode-client-reported.v1`.
- Não exporta prompts, mensagens, títulos, caminhos ou conteúdo de
  ferramentas; apenas IDs de sessão/pai, provider/modelo/variante, tempos,
  outcome, custo reportado e contadores de tokens.
- `session_v2.cost` é convertido para `client_reported_cost_micros` (USD
  assumido; `session_v2` não possui coluna de moeda — o campo
  `client_reported_cost_currency_basis` e `source.currency_assumption` tornam a
  premissa explícita e ela deve ser confirmada antes de conciliar),
  arredondamento half-up por sessão, e mantém
  `client_reported_cost_source = opencode.session_v2.cost`.
- `observed_usage` mantém `source_kind = client_reported_not_proxy_observed`.

## Fronteira financeira (ADR-0031)

| Campo no export | Significado | Pode ser somado a fatura? |
|---|---|---|
| `client_reported_cost_micros` | Valor calculado/registrado pelo cliente OpenCode | **Não**; é custo reportado pelo cliente |
| `observed_usage.*` | Tokens reportados pelo cliente | **Não** como uso do gateway; é cobertura parcial do cliente |
| `monitored_cost_micros` | `null` — o proxy governado não observou esta chamada | Não; ausência de observação é explícita |
| `billed_cost_micros` | `null` — não há evidência de fatura/charge final do provedor | Não; nunca derivar de `session_v2.cost` |
| `reconciled_cost_micros` | `null` — sem conciliação autorizada | Não |
| `billing_variance_micros` | `null` — requer comparável billed + monitored | Não |
| `paid_amount_micros` | `null` — pagamentos são eventos financeiros separados | Não |

`reconciliation_status` permanece `unreconciled`. Quando evidência oficial de
faturamento do provedor estiver disponível, o rbx-ledger deve fazer o match
por conta/provider/modelo/período/moeda e registrar `reconciled_cost` e
`billing_variance` em lifecycle próprio, sem sobrescrever esta evidência
operacional nem transformar custo reportado pelo cliente em custo faturado.

## Snapshot local de 2026-12-31 (evidência, não fatura)

Export realizado nesta máquina em 2026-12-31 com o script acima:

- 7 sessões (`session_v2`), todas com `outcome` registrado;
- `client_reported_cost_total_micros = 1,323,545` (USD 1.323545 reportado pelo
  cliente), dominado pela sessão longa `ses_d36c0262...` em DeepSeek direto;
- tokens reportados: ~3.154M input, ~676k output, ~783k reasoning,
  ~294,8M cache read, ~8,6k cache write;
- `billed_cost_total_micros = null`, `reconciled_cost_total_micros = null`.
- O valor pode crescer enquanto a sessão ativa continuar em uso; o snapshot é
  apenas evidência de exportação e não deve ser apresentado como fatura.

## Limitações e próximos passos

1. O cliente não expõe IDs de request/attempt do Thalamus para chamadas
   diretas; o match com fatura será por conta/modelo/período (agregação
   alocada, não billing exato por chamada) e deve declarar a confiança.
2. Provedores podem cobrar chamadas que o cliente registrou como `failed` ou
   `outcome_unknown`; por isso `billed_cost` não é derivado do status local.
3. O caminho governado (`thalamus/thalamus-auto` via Mint/Thalamus) usa o
   ledger de exposição/`run_ledger` do Thalamus; esses dados são separados do
   export do OpenCode direto.
4. Nenhuma cobrança real, campanha Verentir ou chamada de provedor é
   autorizada por este runbook.
