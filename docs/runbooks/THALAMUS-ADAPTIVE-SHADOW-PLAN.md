# Thalamus — preparação da validação shadow de afinidade adaptativa (P6)

**Status:** **plano e preparação apenas** (2027-01-02). Nenhuma flag shadow
foi implementada/ativada em produção, nenhum pino/sessão existente foi
migrado, nenhuma chamada de inferência paga ou campanha live/shadow foi
executada. A implementação do modo shadow (Fase B) e qualquer Fase C/A-B
dependem de autorização explícita do operador, coordenação com Verentir e
orçamento separado (ver `budget.md`; o teto proposto de USD 5,00 e o snapshot
Mistral ainda exigem aprovação).

Referências: rbx-governance ADR-0505 (afinidade adaptativa), ADR-0031
(FinOps), protocolo Verentir
`verentir/openspec/changes/desktop-model-routing-evaluation/adaptive-affinity.md`
e `budget.md`, `THALAMUS-RESPONSE-RECOVERY.md`,
`THALAMUS-FINOPS-OBSERVABILITY.md` e `THALAMUS-SLIS-SLO-LOAD.md`.

## 1. Objetivo e fronteira

Validar, sem alterar o dispatch real, se a política adaptativa de afinidade
(recomendação de troca de modelo em fronteiras de tarefa, com custo de
classificador/transferência/cache e anti-thrashing) melhora custo líquido e
adequação da tarefa em relação ao pino atual, **sem** degradar qualidade,
latência, disponibilidade ou continuidade e **sem** dispatch duplicado.

Fora de escopo nesta preparação:
- alterar roteamento, pinos, `RouteState` ou respostas em produção;
- chamar provedor/classificador extra para gerar recomendação shadow;
- migrar sessões ativas silenciosamente;
- executar Fase C (A/B live) ou campanha paga.

## 2. Pré-requisitos e estado verificado (2027-01-02)

- **Fase A offline (Verentir):** `demo/desktop-router/test_affinity_policy.py`
  executado localmente nesta data: **7 testes OK** (custo de classificador
  compacto, break-even DeepSeek→Mistral, Luna long-context não mais barato
  que DeepSeek cacheado, anti-oscilação/simulação, hard trigger vs baixa
  confiança, dwell/cooldown/max switches, sem troca dentro de tool loop/fora
  de fronteira). Simulação sintética não é evidência de qualidade nem
  promessa de economia.
- **Casos congelados e rubricas:** definidos por Verentir/TruthMetal
  independentemente da política; precisam estar versionados antes de qualquer
  medição shadow (labels de fronteira de tarefa, classes, rubricas de
  aceitação e holdout separado de casos exploratórios).
- **Tarifa e orçamento:** preços datados do desktop-router/Verentir; o
  orçamento da campanha continua bloqueado para chamadas pagas até aprovação
  explícita. Fase B shadow não adiciona chamada de provedor/classificador:
  deve reutilizar eventos/classificações já existentes ou análise offline de
  recibos/auditoria exportados.
- **Continuidade P1/P2:** replay cifrado, idempotência, wait de in-flight e
  métricas de ledger/storage estão ativos; qualquer instrumentação shadow deve
  preservar `request_id`/chave idempotente e nunca disparar segundo dispatch.

## 3. Desenho proposto da Fase B (não implementado)

### 3.1 B0 — replay offline zero-custo (primeiro passo, sem mudança de runtime)

**Implementado em 2027-01-02 (Verentir PR #18, sem chamadas de provedor):**
`verentir/demo/desktop-router/shadow_b0.py` (+4 testes) consome o export
redigido do ledger e labels opcionais congelados (`task_class`, `boundary`),
usa o mesmo modelo de tarifa/cache/transferência/anti-thrashing do Verentir e
emite oportunidades com `break_even_turns`, `net_expected_saving_usd`,
`policy_switch`/`policy_reason` e aviso explícito de que não é evidência de
qualidade. Evidência preliminar no backup Mint (arquivos em
`/home/psyctl/merovelis/backups/thalamus-p3d-finops-shadow-20270102/`): 1038
turnos com tokens/cache, custo monitorado 3.670.808 micros, cache hit 96,93%
DeepSeek e 94,54% Luna, 5 sessões multi-turn (294 turnos), 0 policy switches
multi-turn; oportunidades só em sessões single-turn (classificação unknown,
sem rubrica de qualidade). Conclusão: manter afinidade/cache como default e
repetir B0 com casos multi-turn congelados do TruthMetal antes de promover
qualquer política. Orçamento comparativo proposto separado (USD 2.00, **não
autorizado**) e matriz de 6 categorias × 4 casos × 2 braços em
`verentir/openspec/changes/desktop-model-routing-evaluation/adaptive-budget-proposal.md`.

1. Exportar do ledger/audit logs apenas campos redigidos já existentes:
   `request_id`/`scope_hash`, modelo executado, `route_class`,
   `classifier_source`, `attempt_index`, tokens/uso observados, custo
   monitorado (ADR-0031), `delivery_state`, latência, `outcome_unknown`,
   fallback/circuit, cache read/write tokens.
2. Correlacionar com os casos congelados do Verentir (mapa autorizado
   separado; não exportar prompt/resposta/token).
3. Rodar o modelo de política Verentir sobre essas sequências para produzir
   recomendações shadow (`recommended_model`, `reason`, `class`, `confidence`,
   custo estimado, prêmio de transferência, break-even, cache assumido/medido)
   e comparar com o modelo pinado real.
4. Nenhum código do gateway é alterado; nenhuma sessão é migrada.

### 3.2 B1 — instrumentação audit-only opt-in (somente após autorização)

Se autorizado após B0:
- Flag explícita e desligada por padrão (ex.:
  `THALAMUS_ADAPTIVE_SHADOW=0`), com ativação por perfil/tenant e rollback
  imediato para desligar.
- Calcular recomendação **sem chamada nova**: reutilizar a classificação
  limitada já produzida no fluxo normal ou regras determinísticas locais; não
  chamar classificador/provedor extra e não alterar o modelo despachado.
- Persistir/emitir evento de auditoria redigido
  `adaptive_shadow_recommendation` (campos: `request_id`/`scope_hash`,
  `pinned_model`, `recommended_model`, `action` = `switch_recommended` |
  `switch_skipped` | `stay`, `reason`, `route_class`, `confidence`,
  `classifier_source`, `transfer_premium_micros`,
  `estimated_saving_per_turn_micros`, `break_even_turns`, `cache_hit_rate`,
  `dwell_turns`, `switches_in_conversation`, `tool_loop_or_compaction`,
  `shadow_version`), sem prompt/resposta/token/segredo.
- Garantir que o evento shadow não altera `RequestLedger`, reservas,
  exposição, replay ou `delivery_state`; `dispatch_occurred` real continua
  sendo o do dispatch pinado.
- Pinos existentes e sessões ativas permanecem intactos; nenhuma reescrita de
  afinidade.

## 4. Métricas de comparação (baseline pinado vs recomendação shadow)

Avaliar nos mesmos casos congelados, estratificando por classe de tarefa,
comprimento da conversa e modelo pinado:
- **Qualidade/aceitação:** rubrica TruthMetal, taxa de sucesso da tarefa,
  recusas e falhas atribuídas; nunca inferir qualidade apenas de custo/latência.
- **Custo:** `monitored_cost_micros` por tarefa bem-sucedida incluindo
  overhead de classificador e prêmio de transferência/cache; manter
  `billed_cost_micros`/conciliação `null` até evidência de fatura (ADR-0031).
- **Cache/transferência:** cache read/write, contexto reenviado, primeira
  chamada sem cache vs turnos subsequentes; usar hit rate/TTL medidos, não
  apenas hipótese de cache quente.
- **Latência e disponibilidade:** latência total e de admissão, timeouts,
  circuit open/fallback, `outcome_unknown`, erros locais e 429.
- **Estabilidade:** taxa de troca por fronteira de tarefa, switches por
  conversa, oscilações/retorno ao modelo anterior, dwell/cooldown respeitados,
  ausência de troca em tool loop/compactação/baixa confiança.
- **Segurança/replay:** zero dispatch duplicado, `X-Idempotency-Replayed`
  preservado, exposição/limites inalterados e rollback comprovado.

## 5. Gates de promoção (congelar antes de olhar resultados)

A promoção para Fase C (A/B live) exige **todos**:
1. Parecer de qualidade do Verentir/TruthMetal sem degradação material por
   classe e no agregado nos casos congelados.
2. Custo líquido monitorado por tarefa bem-sucedida menor após incluir
   classificador, transferência e perda de cache, com margem/histerese
   acordada.
3. Taxa de thrash/switch abaixo do limite congelado; anti-thrashing,
   tool-loop/compactação e baixa confiança respeitados.
4. Nenhum aumento de `outcome_unknown`, dispatch duplicado, 5xx, recusa ou
   indisponibilidade; latência dentro do SLO acordado.
5. Evidência de auditoria redigida, rollback testado e aprovação explícita do
   operador + revisão de budget separada para a Fase C.

Se qualquer gate falhar ou houver dúvida de qualidade/dados, a política
permanece desligada e o pino atual é preservado.

## 6. Coordenação e próximos passos

- **Verentir/TruthMetal:** congelar casos/rubricas/holdout, validar
  recebimento dos campos redigidos e rodar a análise B0; nenhuma campanha paga
  sem autorização.
- **Thalamus:** após autorização, implementar B1 audit-only opt-in, teste
  renderizado/simulado de não-interferência (mesmo dispatch, mesmos custos,
  zero chamada extra) e documentar flag/rollback; só então preparar Fase C com
  budget separado.
- **Infra/operador:** aprovar ou recusar implementação shadow e qualquer
  orçamento; manter `budget_limit` atual inalterado até decisão explícita.
