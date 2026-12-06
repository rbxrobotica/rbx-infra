# Incidente do CMS da Merovelis encerrado

O CMS está acessível por HTTPS, com login validado até o painel autenticado. Na verificação de **6 de dezembro às 00:01 UTC**, o Argo mostrava **Healthy / Synced** na `main`, sem operação ativa. **O sync ficou manual**, com o hook de migração suspenso na `main`.

## Impacto e causas

O acesso ao painel editorial e ao login do CMS ficou indisponível. O host do CMS retornava `404` em HTTP e apresentava o certificado autoassinado padrão do Traefik em HTTPS. O site institucional `merovelis.com/en` respondeu `200` nas sondas.

- **Bloqueio do deploy.** O Pod de migração no `tiger` referenciava `ghcr-pull-secret`, ausente em `rbx-cms`. O pull anônimo recebia `401` do GHCR, embora as imagens e seus digests estivessem disponíveis com a credencial correta. Preso na onda `-1`, o hook impedia a criação das dependências, dos Services e dos Deployments nas ondas seguintes. O Argo mostrava `Healthy` porque o hook ficava fora do cálculo de saúde da aplicação.
- **Falha residual em HTTP.** O `tls` do IngressRoute se aplicava também à regra de redirecionamento, deixando o HTTP simples sem rota correspondente. A correção separou `web` e `websecure` e reutilizou o middleware existente.

## Linha do tempo em UTC

| Data e hora | Evento |
| --- | --- |
| **03/12 14:34:16** | O Argo iniciou a primeira operação observada. Às `18:31:10`, o Pod registrou `FailedToRetrieveImagePullSecret`. |
| **04/12 01:36** | A sondagem confirmou o CMS indisponível, sem Deployments nem endpoints. O Argo seguia `Healthy / OutOfSync`. Às `23:31:06`, outra operação automática iniciou e ficou presa no mesmo hook. |
| **05/12 22:41:55–22:48:06** | A [PR #440](https://github.com/rbxrobotica/rbx-infra/pull/440) entrou na `main` como `342cee2`. O Argo reconciliou o CMS em sync manual. A operação presa foi encerrada, o Job antigo foi removido, o Secret de pull foi criado e o sync seletivo dos sete pré-requisitos terminou com sucesso. |
| **05/12 23:03–23:15** | Uma sonda temporária no `tiger` autenticou pelo Service PostgreSQL em somente leitura. O dump das `02:15:11` foi restaurado em ambiente isolado e o conteúdo das tabelas conferiu com produção. O banco estava na versão `3`, com `dirty=false` e sem locks consultivos antes da liberação. |
| **05/12 23:16:24–23:20** | O único sync completo autorizado, na revisão `c610d0e`, concluiu o hook e terminou às `23:17:55`, com zero retentativas. O HTTPS e o login foram validados. O HTTP simples ainda retornava `404`. |
| **05/12 23:30:58–23:33** | Dois syncs seletivos aplicaram apenas os IngressRoutes de `82edcfee`. O último terminou às `23:32:11`. O HTTP passou a retornar `301` com caminho e query preservados, e o login voltou ao painel autenticado. |
| **05/12 23:52:01–23:54:37** | A [PR #454](https://github.com/rbxrobotica/rbx-infra/pull/454) entrou na `main` como `ce52f55`. A atualização da comparação do Argo confirmou `Healthy / Synced`, sem executar outro sync. |

## Validações de encerramento

HTTP retorna `301` com caminho e query preservados. HTTPS apresenta certificado válido, `/healthz` retorna `200` e o fluxo OIDC chega ao painel autenticado. Web e backend estão com **2/2 réplicas prontas**. A última operação de sync continua sendo a seletiva das **23:32:11 UTC de 5 de dezembro**, e não há Job de migração ativo.

## Evidências

Os [resultados verificados e hashes dos arquivos originais](https://github.com/rbxrobotica/rbx-security/issues/11) têm acesso restrito às equipes autorizadas. Os logs brutos ficam fora do Git.
