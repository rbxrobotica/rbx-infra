# Incidente P0 — HTTP 503 do Mint em 2027-01-01 (policy endpoint removido por readiness)

**Status:** causa raiz identificada; correção e regressões preparadas em
repositório (PRs atualizados); **deploy/sync em produção ainda requer
autorização explícita**. Nenhuma inferência paga de teste foi executada durante
a investigação.

## 1. Resumo executivo

- **Horário do erro no Codex:** `2027-01-01T04:11:27.269Z`, thread
  `01a2c6af-...` (provider `thalamus`, modelo `thalamus-auto`, afinidade
  fixada em `deepseek-flash`).
- **Componente que originou o 503:** o gateway **Mint**, pod
  `mint-deepseek-68bf5856b7-fsjq2`, na fase local `gateway` antes de qualquer
  dispatch, ao receber `ConnectionRefusedError` ao conectar ao Service
  `mint-policy.thalamus.svc.cluster.local:8080`.
- **Por que o Service recusou:** o único pod `mint-policy` foi removido dos
  endpoints porque seu `/readyz` falhou sob saturação de CPU do nó `tiger`
  (load1 subiu de ~14,8 para ~22,9 em 04:11 UTC; CPU idle ~3%). A sonda de
  readiness usava `timeoutSeconds: 1`, `periodSeconds: 5`,
  `failureThreshold: 3`; o `/readyz` do Thalamus consulta o PostgreSQL
  durável, e a sonda estourou por 1 s. O pod continuou rodando (0 restarts),
  mas ficou `Ready=False` e foi retirado do Service; conexões novas receberam
  RST/`ConnectionRefusedError`.
- **Não foi:** compaction, afinidade, admissão, circuit breaker do provedor,
  nó NotReady, quebra do túnel/SSH local, PostgreSQL fora do ar, LiteLLM ou
  indisponibilidade do provedor DeepSeek/Luna/Mistral.
- **FinOps:** **não houve dispatch ao provedor**. A reserva de exposição de
  `259,805 micros USD` (~USD 0,259805) foi criada às `04:11:25.643Z` e
  liberada como `not_dispatched`/`released` com `actual_micros=0`; o request
  ledger ficou `not_executed`, `final_reason=ConnectionRefusedError`,
  `dispatch_started=0`. Nenhum custo monitorado/faturado foi associado à
  chamada interrompida.
- **Sessão:** pode continuar com segurança. A chamada falhou antes do
  policy/provider, não houve stream parcial nem `outcome_unknown`; o pin de
  afinidade `deepseek-flash` permaneceu intacto. O Codex tem
  `request_max_retries=0`; continue manualmente após a correção, sem retry
  automático potencialmente duplicado.

## 2. Timeline correlacionada (UTC)

| Horário (UTC) | Fonte | Evento |
|---|---|---|
| `04:08:53.215Z` | Codex rollout | `task_started` do turno `01a2cf6f-...` |
| `04:09:23.157Z` | Codex rollout | compaction automática (resumo de 8.848 bytes) |
| `04:09:42`–`04:11:21.557Z` | Codex + Mint + mint-policy | **6 chamadas bem-sucedidas** após a compaction (DeepSeek 200; última `attempt_id=df247685...`, `actual_micros=1777`) |
| `04:11:22.263Z` | Mint pod `fsjq2` | `desktop_ingress` correlation `0d7a3bc387458e140d704c754c777bf2` |
| `04:11:24.055Z` | Mint | `idempotency_admitted` request `b4db33f4...` source `codex_turn_metadata` |
| `04:11:24.548Z` | Mint | `admission_admitted` imediato (`queue_wait_ms=66.209`) |
| `04:11:25.643Z` | Mint | `exposure_reserved` `deepseek-flash` 259.805 micros, `pricing_basis=deepseek-peak-ceiling-2026-12-29` |
| `04:11:26–27Z` | Mint | `policy_call` → `mint-policy:8080` recebe `ConnectionRefusedError`; nenhum `PreCallDecision` chega ao `mint-policy` |
| `04:11:27.166Z` | Mint ledger | `request_finished` `exception=true`, `reason=ConnectionRefusedError`, `state=not_executed`; tentativa `475c848f...` `not_dispatched/released/actual_micros=0` |
| `04:11:27.169Z` | Mint audit | `inference_response` HTTP **503**, `reason=gateway_unavailable`, `source=local`, `phase=gateway`, `dispatch_occurred=false` |
| `04:11:27.269Z` | Codex rollout | `task_complete` com erro `unexpected status 503 ...` |
| `04:11:30Z` | Prometheus/KSM | `kube_pod_status_ready{mint-policy}=0`; `mint-policy` `/readyz` falhando |
| `04:11:32Z` | Deployment status | `lastTransitionTime` da condição `Available` do `mint-policy` foi registrado nesse instante; é apenas metadata de transição, não prova que o pod estava `Ready` (KSM mostrou `Ready=0` até ~`04:12:00Z`) |
| `04:12:00Z` | Prometheus/KSM | `mint-policy` volta a `Ready=1`; mais tarde `Ready` transita novamente em `04:17:54Z` (flapping recorrente) |
| `04:11:00–04:11:30Z` | node-exporter | `tiger` load1 `14.8 → 22.89 → 23.1`; CPU idle ~`0.03` |

## 3. Evidências por camada

- **Bridge local/túnel:** o `desktop_ingress` chegou ao pod Mint às
  `04:11:22.263Z`; a porta local `127.0.0.1:18192` e o túnel estavam
  funcionando. Não houve desconexão do cliente antes do 503.
- **Mint:** logs do pod `fsjq2` mostram a sequência completa acima; a exceção
  ocorreu **antes** de `provider_dispatch_recorded`. O outro pod (`99vlc`)
  estava saudável e processando outras chamadas; o balanceamento do Service
  levou esta chamada ao `fsjq2`.
- **Mint-policy:** último `PostCallOutcome` antes da falha foi
  `04:11:17.459Z` (audit `84e02e4d-...`); nenhuma entrada
  `PreCallDecision`/`RouteEnvelope` para a correlação `0d7a3bc...`. Logs sem
  erro de DB; container `thalamus` com 0 restarts.
- **Thalamus Core:** `thalamus-server` sem logs de erro de DB/PG no período
  (`kubectl logs` vazio desde 04:10; último erro r2d2 era de 2026-12-31
  19:35). O binário é o mesmo `sha-4c82e49`, mas a política é um Deployment
  separado.
- **PgBouncer/PostgreSQL:** `jaguar` com load1 ~0.44–0.49 e ~23 GiB
  disponíveis no período; operações de policy/DB imediatamente antes
  funcionaram; não há evidência de indisponibilidade ou saturação do
  PostgreSQL. O `/readyz` do policy é sensível a latência do probe de DB
  dentro do timeout de 1s, mas a causa imediata do RST foi a remoção do
  endpoint por readiness.
- **Kubernetes/nó:** `tiger` permaneceu `Ready`; sem eviction/restart dos pods
  de policy ou Mint. Eventos kubelet: `mint-policy` readiness
  `context deadline exceeded` (x123 em 8h); `caue-policy` idem (mesmo período)
  período); Mint liveness `dial tcp ...:18192 i/o timeout` (x3 em 6h18m). O
  pico de CPU do `tiger` coincide com a falha.
- **Circuit breaker:** a tabela `circuits` registrou
  `deepseek-flash failures=1 last_failure=04:11:26.577Z` **erroneamente**,
  porque `governed_attempt` tratava qualquer exceção como `UNKNOWN_OUTCOME`
  do provedor. Isso foi corrigido como parte do incidente (ver §4); não houve
  abertura de circuito nem dispatch nessa chamada.
- **Compaction/afinidade:** a compaction ocorreu às `04:09:23Z`, seguida por
  seis chamadas 200; a thread estava pinada em `deepseek-flash` e o attempt
  reservado também era `deepseek-flash`. Não houve relação causal.
- **Disponibilidade do provedor:** nenhum `provider_dispatch_recorded` e
  nenhum log de dispatch/erro de provedor para a chamada; o 503 foi gerado
  localmente pelo Mint.

## 4. Correção preparada

1. **Probes/GitOps dos policies:** `apps/prod/thalamus/desktop-policy.yml`
   + `policies/*.json` + `configMapGenerator` no `kustomization.yml` passam a
   declarar `mint-policy` e `caue-policy` com:
   - `startupProbe` `/healthz` (timeout 5 s, failureThreshold 6);
   - `readinessProbe` `/readyz` `timeoutSeconds: 5`, `periodSeconds: 10`,
     `failureThreshold: 3` (antes 1 s/5 s/3);
   - `livenessProbe` `/healthz` `timeoutSeconds: 5`, `periodSeconds: 20`;
   - ConfigMaps de política content-hashed e imagem pinada pelo `kustomization`
     (`sha-4c82e49`); ambos com `THALAMUS_DURABLE_AUDIT=on`.
   Os Deployments existentes estavam fora do GitOps e com probes antigas de
   1 s, apesar de o `thalamus-server` já usar 5 s desde o incidente de
   2026-12-30.
2. **Retry seguro apenas de conexão recusada:** `mint-baseline.py` e
   `caue-baseline.py` agora tentam `policy_call` até 3 vezes somente quando o
   connect TCP falha com `ConnectionRefusedError` (antes de enviar o request;
   backoff 0,25 s + 0,5 s, log `policy_connect_retry`). O `ConnectionRefusedError`
   ocorre no `connect()` antes de qualquer byte HTTP, portanto não cria
   `PreCallDecision`/audit duplicado nem em `dispatch` nem em `release`; não há
   retry de provider, de `ConnectionResetError` ou de outcome desconhecido.
3. **Circuit breaker não é envenenado por falha local:** `render.py` marca
   `dispatch_started=True` somente depois de `mark_dispatch_started`; falhas
   pré-dispatch (policy recusando conexão, policy denial) encerram o circuit
   como 403/não-falha em vez de `UNKNOWN_OUTCOME`. Exceções após dispatch
   continuam `UNKNOWN_OUTCOME`/`outcome_unknown`, sem redispatch.
4. **Cauê:** a mesma correção se aplica ao bridge Cauê (`caue-policy` tem o
   mesmo probe de 1 s e readiness warnings; `caue-baseline.py` recebeu o
   mesmo retry e a mesma contabilidade de circuit). Os testes cobrem ambos os
   perfis. Ambos os Deployments usam `RollingUpdate` com
   `maxUnavailable: 0/maxSurge: 1` para adoção GitOps sem matar a única
   réplica antes da nova ficar pronta (evita repetir a janela de 503).
5. **Regressões:** `test_request_ledger.py` cobre 503 pré-dispatch sem
   dispatch, reserva liberada e circuit sem falha; `test_gitops_policy_probes.py`
   cobre probes ≥5 s, startupProbe, GitOps/configMapGenerator e os modelos
   permitidos. `test_router`, `test_p2_failover`, `test_rollout_check` e
   `test_gitops_render_sync` continuam verdes (92 testes no desktop-router).
6. **Achado durante o próprio rollout (2027-01-01 12:42–14:04 UTC):** o PR #506
   também trouxe probes `exec` Python para Mint/Cauê; sob a saturação de CPU
   do `tiger` (PSI ~97%) cada probe virou um processo Python lento, consumindo
   CPU e estourando timeout. O `thalamus-caue` (Recreate, réplica única) entrou
   em restart loop e ficou sem endpoint por alguns minutos; o rollout do Mint
   criou pods extras/Pending e o apiserver/etcd do `tiger` ficou lento. Ação
   emergencial aplicada e refletida no GitOps: probes de `startup`/`readiness`
   de Mint e Cauê trocadas para **`tcpSocket` nativo** (`desktop` 18192 no
   Mint; `callback` 4000 no Cauê; a frente do Cauê é loopback-only), timeout
   1 s, período 5 s; `/readyz` permanece para verificação autenticada/manual.
   Cauê voltou 2/2 e Mint 2/2 com endpoints ativos; pods antigos/Pending foram
   removidos. Lição: probes não devem executar Python em pods com request de
   CPU baixo em nó saturado; `tcpSocket`/HTTP de kubelet não criam processos
   no container. A estratégia `Recreate` de Cauê e a réplica única continuam
   um risco de janela de indisponibilidade até o gate de capacidade N-1.

## 5. Segurança da sessão e FinOps

- A thread Codex pode continuar; o turno falhou antes do policy/provider, sem
  stream parcial, sem resposta envenenada e sem `outcome_unknown`.
- Não repetir automaticamente o turno via cliente/harness; após o deploy
  autorizado, uma nova tentativa manual (ou continuação da thread) é segura.
  O ledger `not_executed` não bloqueia uma nova tentativa e não há exposição
  financeira pendente (`reserved` foi liberado; `actual_micros=0`).
- Nenhum custo de provedor foi gerado pela chamada interrompida; nenhum
  `monitored_cost`/`billed_cost`/`reconciled_cost` deve ser lançado. A reserva
  temporária não é gasto.

## 6. Deploy/rollback (requer autorização)

1. Backup dos Deployments/ConfigMaps atuais (`rollout_check.py preflight`) e
   **preflight de adoção:** rodar `kubectl diff -k apps/prod/thalamus` e
   comparar `spec.selector.matchLabels` vivo de `mint-policy`/`caue-policy`
   (`app: mint-policy`/`app: caue-policy`) com o overlay; selector é imutável
   e qualquer divergência deve abortar antes do apply. Conferir também os
   nomes dos ConfigMaps vivos que serão substituídos pelos hasheados.
2. Revisar e mergear os PRs; sincronizar `thalamus` manualmente sem prune
   (ou `kubectl apply -k apps/prod/thalamus`) para adotar policies com probes
   de 5 s, `RollingUpdate maxUnavailable: 0/maxSurge: 1` e ConfigMaps
   hasheados. O sync criará um novo pod antes de terminar o antigo; se o
   cluster não tiver CPU para o surge, o rollout fica Pending em vez de gerar
   outage (verificar capacidade antes; o P0 mostrou que o `tiger` saturado
   pode tornar mounts/containers lentos e gerar atraso de apiserver/etcd).
   Validar `/readyz`/`/healthz`, endpoints prontos, 0 restarts e ausência de
   eventos de timeout de probe; para Mint/Cauê, usar probes `tcpSocket`
   (`desktop`/`callback`) e evitar `exec` Python nesses pods.
3. Sync de `llm-gateway` para Mint/Cauê com retry/circuit fix; verificar
   `/readyz` e logs; não executar inferência paga desnecessária.
4. Rollback: reverter revisão/sync para a imagem/config anterior ou
   restaurar Deployments/ConfigMaps do backup; o estado de circuit/ledger em
   SQLite não deve ser editado manualmente. O `failures=1` deixado pelo
   incidente em `deepseek-flash` decai naturalmente (>120s sem falhas e
   sucesso zera contadores); não editar o SQLite em produção.
5. Follow-up de HA (ADR-0503): policy tem 1 réplica; segunda réplica +
   anti-affinity/PDB exigem capacidade N-1 aprovada e orçamento; os probes de
   5 s e o alerta `RBXThalamusPolicyNotReady` (30s) reduzem o flapping e
   detectam queda, mas não removem o SPOF de policy única nem a pressão de
   CPU do `tiger`; revisar no gate 0 (alvo 2027-01-15).
