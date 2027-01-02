# Thalamus — armazenamento desacoplado de respostas de replay (Fase 1 ADR-0506)

**Status:** desenho e protótipo local (2027-01-02). Nenhum backend de objeto
foi provisionado/contratado e o gateway de produção continua no SQLite
endurecido; a compressão v3 (`THALAMUS_RESPONSE_COMPRESSION=gzip`, default
`none`) foi implementada/testada no `ResponseVault` (gzip antes do AES-GCM,
prefixo `v3`, decripta `v2`+`v3`, só usa gzip se menor; 2 testes de regressão)
mas **não foi ativada em produção**.

## 1. Problema medido

- Respostas `gpt-6-luna` observadas em produção em 2027-01-02 têm
  ~2,1–2,4 MiB de ciphertext cada (14 respostas ativas ≈30,9 MiB); o limite
  total é 128 MiB e a retenção 900 s.
- Gravar BLOBs desse tamanho no SQLite WAL contribuiu diretamente para o P0 de
  contenção de lock de 18:17 UTC (ADR-0506 §2.1): cada resposta reescreve
  ~525 páginas WAL e o purge posterior reescreve outro tanto.
- No PostgreSQL, `BYTEA`/TOAST evita o lock single-writer do SQLite, mas ainda
  gera WAL/IO de ~2 MiB por resposta e exige vacuum/backup maiores. A decisão
  de onde armazenar ciphertext deve ser explícita.

## 2. Opções avaliadas

| Opção | Vantagens | Custos/riscos | Veredito Fase 1 |
|---|---|---|---|
| `response_blobs` BYTEA no PostgreSQL (mesma transação) | simples, atômico com ledger, sem dependência extra | WAL/IO ~2 MiB/resposta, TOAST/vacuum, backup/PITR maior | fallback/testes e respostas pequenas |
| Filesystem content-addressed em PVC compartilhado (`THALAMUS_BLOB_DIR`) | sem custo variável; remove BLOB do WAL principal; atômico tmp+fsync+rename; backend já implementado em `blob_store.py` | continua preso a um nó/PVC; não resolve HA multi-nó | transição single-node / staging |
| Object storage S3-compatível (B2/S3/equivalente) com cifragem antes do upload | desacopla blobs do DB e do nó; suporta réplicas multi-nó; retenção/lifecycle por objeto; barato em bytes | latência/dependência de rede; consistência eventual; precisa GC de órfãos e credenciais/endpoint privado | **alvo para HA multi-nó**, após orçamento/rede/segurança da Infra |
| Comprimir plaintext antes de cifrar (gzip/zstd) | reduz muito respostas JSON/SSE repetitivas; menos WAL/rede/objeto | ineficaz em conteúdo de alta entropia/base64; exige novo formato/versionamento e benchmark real; deve ocorrer antes da cifra | recomendado com flag/threshold após benchmark aprovado |
| Guardar só hash/ID no ledger e resposta em arquivo local por request | simples | mesma limitação single-node do PVC; mais arquivos/GC | não preferido vs content-addressed |

## 3. Protótipo e contrato

`infra/llm-gateway/coordination-api/blob_store.py` implementa a abstração
`BlobStore` com:

- metadados em `response_blobs(ref PK, request_id, backend, ciphertext, bytes,
  sha256, created_at, expires_at)`;
- `put/get/delete/purge_expired/stored_bytes/stats` com verificação de tamanho
  e SHA-256 na leitura;
- backend `postgres` (BYTEA) e `filesystem` (arquivo content-addressed em
  `objects/<2>/<sha256>`, tmp + fsync + rename + fsync de diretório);
- o ledger guarda apenas `response_ref`, `response_size`, `response_expires`
  e `response_stored`; a transação do ledger não transporta o BLOB nos
  backends desacoplados;
- `response_store_limit_bytes` (128 MiB), retenção 900 s e `purge_expired`
  continuam aplicados; expirado/corrompido nunca é replayable;
- `BlobStore` filesystem usa objeto content-addressed com chave única por
  `request_id` (evita colisão de expiração/exclusão entre tenants/requests) e
  remoção diferida até commit; `reconcile_blob_storage`/endpoint
  `/v1/maintenance/reconcile_blobs` remove metadados/arquivos órfãos e marca
  registros sem blob como `completed_no_replay` (replay `replay_unavailable`,
  sem nova tentativa/custo);
- `ResponseVault` no gateway suporta compressão opt-in `v3` (gzip no plaintext
  antes da cifra; cabeçalho/versão distinguem v2/v3; rotação de chave
  compatível); padrão `none` preserva v2 até benchmark/rollout aprovados;
- rotina de migração `migrate_sqlite.py` copia `response_enc` para o backend
  escolhido e reconcilia contagem/bytes.

Para backend de objeto, a mesma interface pode ser implementada com cliente
S3 (PutObject/GetObject/DeleteObject/listagem por prefixo/lifecycle); a chave
do objeto pode ser `sha256`/`request_id`, o upload ocorre com ciphertext
AES-256-GCM já autenticado (AAD=`request_id`) e o commit do ledger é a fonte
de verdade; blobs sem referência após crash são coletados por GC assíncrono.
A API não precisa conhecer a chave de cifra se o gateway cifra antes do
upload (modelo Phase 1); mover a cifra para a API exige custódia/rotação de
chaves no serviço conforme ADR-0506.

## 4. Benchmark sintético de compressão e custo

Script:
`scripts/benchmark-thalamus-replay-storage.py` (somente dados sintéticos,
sem prompts/provedor; resultado salvo em
`/tmp/opencode/replay-bench.json` nesta validação). Alvo de 2,2 MB:

| Payload sintético | Raw | Gzip nível 6 | Razão | Economia | Tempo gzip |
|---|---:|---:|---:|---:|---:|
| JSON repetitivo | 2.200.000 | 11.792 | 0,54% | 99,46% | 4,4 ms |
| SSE repetitivo | 2.200.000 | 25.461 | 1,16% | 98,84% | 5,9 ms |
| Alta entropia/base64 | 1.466.754 | 1.111.158 | 75,76% | 24,24% | 30,5 ms |

**Interpretação:** JSON/SSE típicos de resposta de modelo podem comprimir
muito antes de cifrar; conteúdo de alta entropia (mídia/base64/raciocínio
cifrado) ganha pouco. Portanto a compressão deve ser **opcional por
tamanho/tipo**, aplicada ao plaintext antes do AES-GCM, com formato versionado
(ex.: prefixo `v3`/flag de compressão), limite de expansão/CPU e benchmark
com uma amostra real sanitizada aprovada antes de habilitar em produção.
Ciphertext atual (`v2`) é incompressível e permanece compatível.

Custo de objeto (referências públicas de tabela, sem contratação; 128 MiB é o
teto e ~30 MiB o ativo observado):
- armazenamento: ~US$ 0,0002–0,0007/mês para 30 MiB e ~US$ 0,0008–0,003/mês
  para 128 MiB (B2/S3 Standard), ou seja, custo de bytes desprezível;
- requisições: ~US$ 0,005/1.000 PUT ou GET; 1.000 requests/mês com 1 PUT + 1
  GET ≈ US$ 0,01/mês (referência aproximada), dominando o custo de bytes;
- custo operacional real: endpoint privado/credenciais/rotação, monitoração
  de erros/latência, lifecycle/GC, egress/rede e dependência de availability;
  objeto storage não deve ficar no caminho crítico sem timeout/fail-closed e
  fallback de replay indisponível (nunca novo dispatch).

## 5. Recomendação Fase 1

1. Manter `PostgresBlobStore` para testes e respostas pequenas; habilitar
   `FilesystemBlobStore` em staging/single-node para validar latência/GC.
2. Para o alvo HA multi-nó, usar **object storage S3-compatível privado** com
   backend `BlobStore` atrás de interface, cifragem no gateway antes do
   upload, metadados no PostgreSQL e GC de órfãos; provisionamento/custo/
   endpoint dependem de aprovação da Infra-resiliência.
3. Compressão gateway-side `v3` (gzip) já prototipada atrás de flag desligada
   por padrão, com compatibilidade `v2`/`v3`/rotação testada; falta benchmark
   de amostra real sanitizada e aprovação; não ativar sem evidência de economia
   líquida e CPU aceitável.
4. Critérios de aceitação: replay íntegro pós-migração/rotação, expiração/
   purge sem vazamento/órfãos, limite 128 MiB, latência de PUT/GET medida,
   falha de blob nunca gera dispatch novo, custo estimado aprovado.
