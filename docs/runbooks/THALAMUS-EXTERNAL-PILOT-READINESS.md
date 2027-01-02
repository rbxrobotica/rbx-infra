# Thalamus — prontidão comercial e critérios de aceitação para cliente-piloto externo

**Status:** avaliação de prontidão (2027-01-02). Nenhum cliente externo está
autorizado por este documento; é um checklist objetivo de go/no-go e um mapa
de lacunas para o primeiro cliente-piloto **externo à Merovelis**. Preserva
ADR-0031 (FinOps), ADR-0503/0506 (HA/storage), ADR-0504 (OpenCode dual-path)
e as fronteiras de autorização de produção.

Referências: `THALAMUS-CLIENT-ONBOARDING.md`,
`THALAMUS-CLIENT-SUPPORT.md`, `THALAMUS-FINOPS-OBSERVABILITY.md`,
`THALAMUS-RESPONSE-RECOVERY.md`, `THALAMUS-LEDGER-STORAGE.md`,
`THALAMUS-HA-CAPACITY-REQUIREMENTS.md`, `THALAMUS-POSTGRES-MIGRATION-PLAN.md`,
`THALAMUS-SLIS-SLO-LOAD.md` e ADR-0506.

## 1. Resumo executivo de prontidão

| Pilar | Estado atual (2027-01-02) | Veredito para piloto externo |
|---|---|---|
| Provisionamento | Onboarding manual via runbook, ConfigMaps/Secrets/pass, policies Mint/Cauê; sem self-service/API de tenant | **Parcial** — exige procedimento reproduzível e responsável nomeado por tenant |
| Isolamento multi-tenant | Cauê valida JWT Zitadel (`sub`/org), isola chaves/ledger/afinidade/escopos e testa cross-tenant; Mint atual é perfil desktop único com token compartilhado | **Parcial/Bloqueador para mais de um usuário Mint** — piloto externo deve usar identidade por tenant/usuário (Cauê/JWT ou credencial dedicada por perfil) e provar isolamento |
| Governança de acesso | Zitadel/JWT no Cauê, secrets em `pass`/K8s, policies Thalamus, RBAC mínimo; break-glass/support access e revisão periódica não formalizados | **Parcial** |
| Políticas FinOps | ADR-0031 implementado; exposure caps, orçamento de política, exportador read-only, dashboard Prometheus, métricas de custo monitorado/evitado estimado, reconciliação técnica proposta | **Parcial** — budget autorizado, tarifas, evidência de fatura e termos comerciais precisam ser acordados |
| Onboarding | `thalamus-client-doctor.py`, templates Codex/OpenCode, wrapper Workstation, runbook e suporte por sintoma; validação local Leandro e Cauê produção | **Pronto com acompanhamento** |
| Observabilidade | `/metrics`, 3 targets Prometheus up, dashboard Grafana consolidado, PrometheusRule validado; retenção Prometheus 7d limita SLO 30d | **Parcial** — alertas testados por health/inatividade; faltam firing drills/on-call e retenção/SLO histórico |
| Suporte/recuperação | Runbooks de resposta/replay/reconciliação, storage, clientes; sem SLA/on-call formal nem drill de incidente com cliente | **Parcial** |
| Qualidade de serviço | 116 testes bridge, carga simulada (normal/pressão/1MiB/multi-tenant/subagentes), SLOs propostos; sem evidência de qualidade por rubrica em casos congelados do cliente | **Parcial** — critérios de qualidade do piloto precisam ser congelados |
| HA/arquitetura | SQLite single-node `local-path` em `tiger`; PostgreSQL HA/coordination API apenas em plano (ADR-0506), sem N-1 | **Bloqueador para SLA crítico** — exige migração/HA aprovados ou aceite formal de risco single-node do piloto |

Conclusão: o Thalamus está pronto para um **piloto controlado com design
partner** somente após cumprir os critérios objetivos da seção 3 (ou registrar
aceite explícito de risco para itens não bloqueantes). Para SLA de produção
crítica, a migração PostgreSQL HA/coordination API e N-1 são gate obrigatório.

## 2. Requisitos por pilar e lacunas

### 2.1 Provisionamento

- Identidade do tenant no emissor (Zitadel org/app/role) e token/JWT próprio
  (nunca reutilizar token desktop compartilhado do Mint).
- Policy Thalamus por perfil/tenant: modelos permitidos, budget/exposure cap,
  quotas/filas, limites de resposta, retenção 900 s, replay/keys.
- Secrets por perfil em `pass` + Secret K8s (`*-response-vault` com rotação),
  credenciais de provedor separadas quando aplicável, rede/túnel/Tailscale,
  DNS/certificado se houver entrada externa.
- Procedimento versionado de alta/rotação/revogação/offboarding; checklist
  assinado; dry-run em ambiente de teste; inventário de quem acessa o quê.
- **Lacuna:** falta automação de provisionamento/revogação e inventário de
  tenants; hoje é manual por runbook.

### 2.2 Isolamento multi-tenant

- `tenant`/`user` derivados somente de JWT verificado; nunca de header não
  autenticado; cross-tenant item/response/affinity negado e auditado.
- Chaves de replay e ledger escopadas por tenant/cliente; respostas cifradas
  com AAD=`request_id`; mesmo PVC SQLite é single-node, mas isolamento lógico
  deve ser testado com múltiplos tenants/usuários concorrentes (testes locais
  4 tenants × 8 usuários já passaram; production Cauê prova JWT por usuário).
- Filas/limites e exposure caps por tenant/usuário; circuit breaker por
  modelo; logs/export sem prompt/resposta/token e com `session_hash`.
- **Lacuna:** Mint atual é perfil desktop único (`user=mint-desktop`) com token
  compartilhado; para piloto externo usar Cauê/JWT ou criar perfil/token
  dedicados por cliente. Não há isolamento de chave criptográfica por tenant
  (mesma vault key por perfil) — decidir se é requisito contratual.

### 2.3 Governança de acesso

- Papéis Zitadel/operador, menor privilégio Kubernetes, service accounts,
  NetworkPolicies; suporte com acesso temporário/auditado; segregação entre
  operador Merovelis e administrador do cliente.
- Custódia/rotação de segredos (`pass`/Secrets), revogação de credenciais em
  janela acordada, registro de aprovações de budget/policy.
- **Lacuna:** runbook de suporte/break-glass e revisão de acessos não estão
  formalizados; definir matriz RACI e janela de revogação (ex.: ≤15 min).

### 2.4 Políticas FinOps

- `budget_limit` autorizado do cliente (governança) distinto de exposure cap
  técnico; tarifa datada/versionada; budget/quota por tenant; stop rules em
  falha de preço/limite/exposição; sem retry de `outcome_unknown`.
- Visibilidade: dashboard Grafana (agregado) + exportador read-only por
  tenant/usuário/sessão/tarefa/modelo/provedor; custo monitorado vs
  reservado/exposure vs billed/reconciled/paid explicitamente separados.
- Reconciliação com provedor via arquivo normalizado e script técnico;
  faturamento/contrato e pagamento fora do ledger Thalamus (rbx-ledger).
- **Lacuna:** budget comercial do cliente, tarifa/contrato, coleta de
  evidência de fatura e relatório periódico ainda precisam ser acordados;
  métricas Prometheus não têm dimensão por tenant (usar export).

### 2.5 Onboarding e experiência

- Configs Codex/OpenCode/Cauê via templates, `thalamus-client-doctor.py` +
  wrapper Workstation, `/models` autenticado 200, `/readyz` ok, retry Codex
  1/1 validado, OpenCode auto-retry; mensagens de erro acionáveis;
  `THALAMUS-CLIENT-SUPPORT.md`; sessão de handoff com o usuário.
- **Lacuna:** validação efetiva no computador/ambiente do cliente-piloto
  (incluindo idioma/erros exibidos, token, firewall/túnel) só ocorre no
  onboarding real; refresh 401 de `/models` em Codex app deve ser comunicado
  como cosmético ou ajustado no cliente.

### 2.6 Observabilidade e suporte

- Dashboard Grafana `Thalamus — Operações, SLOs e FinOps`, alertas
  `rbx-thalamus-desktop-observability` (storage, expirados, DB/WAL, replay,
  out_of_unknown, scrape, admissão, rejeições, erro, circuito, entrega),
  `/readyz`/`/metrics`, correlation_id em erro/logs.
- Executar e documentar **drills de alerta** (firing/resolved sintéticos),
  on-call/canal de suporte, SLA de primeira resposta, relatório semanal,
  revisão de incidentes; Prometheus retention 7d exige relatório/export para
  SLO mensal.
- **Lacuna:** sem alert firing drill/on-call/SLA formal no momento; validar
  alertas via promtool/firing sintético antes do piloto.

### 2.7 Suporte e recuperação de incidentes

- Runbooks: resposta/replay/expiração/reconciliação `outcome_unknown`,
  storage/SQLite/WAL/purge, rotação de chave, restore de backup, rollback
  ArgoCD/GitOps, suporte clientes; contatos e severidades.
- **Lacuna:** sem drill de restore/rollback SQLite documentado com o cliente;
  incidente de ConfigMap grande (2027-01-02) reforçou a necessidade de
  rollback/backup e gate de deploy; single-node sem HA.

### 2.8 Qualidade de serviço

- SLOs propostos em `THALAMUS-SLIS-SLO-LOAD.md`; testes carga simulados;
  baseline de respostas extensas/multi-tenant/subagentes; circuit/fallback;
  qualidade por rubrica do cliente (engenharia, economia, logística, pesquisa
  de mercado, análise documental, uso de ferramentas) precisa ser definida
  pelo cliente/TruthMetal.
- **Lacuna:** sem rubrica/casos congelados do cliente nem janela piloto
  observada; definir qualidade mínima, latência p95 aceitável e taxa de
  fallback/erro.

## 3. Critérios objetivos de aceitação (gate go/no-go do piloto)

Todos os itens **Obrigatórios** devem ter evidência (arquivo/PR/log redigido)
antes do go-live; itens **Condicionais** exigem aceite escrito do operador e
do cliente se não concluídos.

### A. Identidade, acesso e isolamento (obrigatório)
1. Tenant-piloto com identidade própria no emissor (JWT Zitadel ou perfil/
   token dedicado), sem reutilizar segredo/token de outro cliente; token
   file 0600; `thalamus-client-doctor` retorna `ok=true` com `/models` 200 e
   `/readyz` `ready=true`,`storage=ok`.
2. Testes de isolamento: 100% das tentativas cross-tenant de item/resposta/
   afinidade negadas (`cross_tenant_access_denied`) e auditadas; JWT
   inválido/expirado/audience/issuer errado negado; header não autenticado não
   escolhe tenant; logs/export não contêm prompt/resposta/token.
3. Política de acesso/suporte/break-glass e procedimento de revogação de
   credencial em ≤15 min documentados; segredos em `pass`/Secrets e rotação
   testada (vault ativo + `previous-key`).

### B. Provisionamento (obrigatório)
4. Checklist de provisionamento versionado com responsáveis, policy do
   tenant, modelos permitidos, limites/filas, budget/exposure cap, retenção
   900 s e alerta de budget; dry-run em ambiente de teste aprovado.
5. Provisionamento/rollback/offboarding executável por outra pessoa do time
   seguindo o runbook sem conhecimento tribal; inventário de tenants atualizado.
   (Automação completa pode ficar como melhoria se o runbook for reprodutível.)

### C. FinOps (obrigatório)
6. `budget_limit` do piloto autorizado por escrito, distinto de exposure cap;
   pricing/tarifa datada e stop rules documentados; alertas de consumo
   configurados (ex.: 50%/80%/100% do budget/exposure) e testados.
7. Exportador read-only validado com dados do tenant (por tenant/usuário/
   sessão/tarefa/modelo/provedor), campos `billed_cost`/`reconciled_cost`/
   `paid_amount` explicitamente `null` até evidência de fatura; custo de
   replay idempotente estimado separado de custo real; relatório periódico
   combinado com o cliente.

### D. Observabilidade e SLO (obrigatório)
8. Dashboard Grafana acessível com disponibilidade, latência, erros, filas,
   circuitos, fallback, replay, entrega e FinOps; targets Prometheus `up`;
   `RBXThalamusDesktop*` sem falso disparo em 24h.
9. Pelo menos um **alerta firing/resolved drill** documentado (sintético ou
   janela controlada) e on-call/canal de suporte com primeira resposta
   acordada (ex.: ≤30 min em horário comercial, ≤2h fora; crítico ≤30 min).
10. Os SLOs propostos (disponibilidade ready ≥99,9%; continuidade
    `delivered/(delivered+interrupted)` ≥99,5%; zero dispatch duplicado;
    expirados purgados ≤60 s; `outcome_unknown` triado ≤15 min) são aceitos
    para a janela piloto e monitorados com relatório semanal; limitação de
    retenção Prometheus 7d explicitada.

### E. Confiabilidade/continuidade (obrigatório; HA condicional/risco)
11. Testes de continuidade no tenant-piloto: retry idêntico com replay 200
    (`X-Idempotency-Replayed: true`) sem segundo dispatch; corte antes/durante/
    depois de dispatch; restart de gateway; troca de réplica/replay; expiração
    e chave rotacionada; zero cobrança duplicada; `outcome_unknown` não
    reenviado automaticamente e reconciliado conforme runbook.
12. Backup SQLite consistente via backup API + `integrity_check` + restore
    testado/rollback documentado; procedimento de rotação/incidente drill
    executado. **Para SLA crítico**, conclusão da migração PostgreSQL HA/
    coordination API e N-1 com failover/PITR testados; caso contrário, aceite
    escrito de risco single-node (`tiger`/PVC) e limitação de SLA.

### F. Experiência e qualidade de serviço (obrigatório)
13. Validação real no ambiente do cliente-piloto (Codex/OpenCode/Cauê):
    doctor ok, requisição mínima concluída e entregue, sem chamada direta
    não governada quando o caminho acordado é Thalamus; mensagens de erro
    acionáveis verificadas para pelo menos auth, admissão 429, budget/quota e
    falha de provedor; usuário recebeu onboarding/handoff e canal de suporte.
14. Casos congelados por domínio acordados com o cliente (mínimo: engenharia,
    economia, logística, pesquisa de mercado, análise documental e uso de
    ferramentas, com tool loop/compactação quando aplicável) e critérios de
    aceitação definidos: taxa de sucesso/qualidade mínima, latência p95,
    comportamento de fallback/circuito e limite de erro. Baseline local já
    cobre carga/respostas extensas/subagentes; evidência de qualidade real é
    coletada na janela piloto.

### G. Segurança/privacidade/contrato (obrigatório antes de dados sensíveis)
15. Dados/residência/DPA/aceite de uso, retenção de logs (sem conteúdo),
    resposta cifrada 900 s/limite 128 MiB, isolamento de chaves/tenants e
    direito de exclusão/offboarding documentados; nenhum segredo em Git/log.

## 4. Plano mínimo sugerido de piloto (após gate)

- Fase 0 (1–2 dias): provisão do tenant-piloto, policy/limits/budget, secrets,
  doctor/onboarding, dry-run de qualidade e alert drill.
- Fase 1 (1–2 semanas): uso controlado com usuários designados e casos
  congelados; revisão semanal de SLOs, FinOps, incidentes e feedback;
  nenhum aumento de escopo/budget sem aprovação.
- Fase 2 (go/no-go): revisar critérios da seção 3, incidentes, custo/latência/
  qualidade, lacunas HA; decidir expandir, condicionar ou encerrar. Para
  produção crítica, executar antes a migração PostgreSQL HA/ADR-0506 e N-1.

## 5. Lacunas bloqueadoras e ações recomendadas

1. **HA/single-node:** executar `THALAMUS-POSTGRES-MIGRATION-PLAN.md` após
   gates de Infra-resiliência, ou obter aceite formal de risco limitado para
   piloto design-partner.
2. **Identidade por cliente:** proibir token Mint compartilhado para piloto
   externo; provisionar Cauê/JWT ou perfil/token dedicado e provar
   isolamento/revogação.
3. **FinOps comercial:** definir budget/tarifa/termos, relatório periódico e
   reconciliação de fatura por tenant; manter ADR-0031 rigorosamente.
4. **Observabilidade/SLO:** adicionar drill de firing de alerta, retenção/
   relatório para SLO mensal (Prometheus 7d) e on-call/SLA de suporte.
5. **Qualidade:** congelar casos/rubricas com o cliente (TruthMetal/Verentir
   para avaliação de roteamento; não confundir shadow/economia com evidência
   de qualidade).
