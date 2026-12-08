# Operação da coleta automática — etapa 25

## Verificar antes de ativar

O workflow **Coleta diária de preços** tem dois modos manuais:

- **verificar** (padrão): consulta uma página JSON de até três produtos por
  alvo Shopify, com limite de resposta, timeout e validação de redirecionamento.
  Confere preços positivos na amostra sem banco, gravação ou IA. Não garante
  que todas as páginas ou variantes da coleta completa funcionarão.
- **coletar**: executa o scraper existente com banco, IA, lease de exclusão,
  limite de tempo e registro em `scrape_runs`. Pode consumir créditos da API.

Prévia local sem instalar dependências externas:

```bash
python api/check_scheduled_scrape.py --targets '["https://pedalokos.com.br/collections/componentes"]'
```

Também aceita `COLETA_URLS_JSON` no ambiente. A prévia não carrega `.env`.
O modo de gravação continua usando `python api/run_scheduled_scrape.py`,
que carrega `api/.env` quando disponível.

## Configuração no GitHub

Em **Settings → Secrets and variables → Actions**, configure:

| Tipo | Nome | Conteúdo |
|---|---|---|
| Secret | `DATABASE_URL` | Conexão da mesma base do site |
| Secret | `OPENAI_API_KEY` | Chave da API usada pela categorização |
| Variable | `COLETA_URLS_JSON` | Lista JSON explícita de URLs de lojas configuradas |
| Variable | `COLETA_AUTOMATICA_ENABLED` | `true` apenas depois de validar uma execução completa |

Essas configurações são do repositório; variáveis do Render não são
automaticamente compartilhadas com o GitHub Actions. Não envie segredos no
chat, em arquivos do projeto ou mensagens de commit.

1. Confira a migração `015_agendamento_precos.sql` no banco.
2. No Actions, escolha **Coleta diária de preços → Run workflow → verificar**.
3. Corrija TLS, endpoints ou preços ausentes apontados pela prévia.
4. Execute manualmente no modo **coletar** e confira o resumo do job.
5. Acesse `/admin/coletas` com uma conta administradora para verificar o
   histórico e a data dos preços. A revisão de produtos oferece um link.
6. Somente depois defina `COLETA_AUTOMATICA_ENABLED=true` para executar
   diariamente às 09:17 UTC (06:17 em Brasília). Push não inicia coleta.

## Acompanhamento

O job publica um resumo com fontes concluídas/falhas e quantidade processada.
`COLETA_RELATORIO_PATH` permite salvar esse resultado em JSON, sem mensagens
brutas de exceção ou credenciais. No workflow, o caminho é temporário e o
resumo fica na página da execução. Uma prévia não registra coleta de produtos.

O painel administrativo mostra as últimas 30 execuções e produtos ativos
consultados nas últimas 36 horas. Uma execução `running` há mais de 75
minutos é exibida como sem conclusão; isso sinaliza investigação, sem
alterar o registro ou afirmar que um processo ainda está vivo. Uma consulta
recente de alguns produtos não comprova atualização integral do catálogo.

Falhas mantêm código de saída diferente de zero, visível no Actions. Use as
notificações de falha do GitHub para sua conta; não foi configurado envio de
mensagens a terceiros pelo projeto.

## Evidências anteriores de 17/11/2026

- A consulta somente de leitura ao banco configurado localmente encontrou
  zero execuções em `scrape_runs`.
- A prévia real do alvo configurado falhou na verificação TLS
  (`SSLCertVerificationError`, código de verificação 10). A verificação do
  certificado foi mantida; não foi declarado sucesso nem gravado produto.
- O ambiente local não fornece `OPENAI_API_KEY` nem `COLETA_URLS_JSON`.
  Os secrets/variables do repositório não foram inspecionados ou alterados.
- A ativação recorrente e uma coleta completa com IA/banco seguem pendentes
  de configuração e resolução da falha de TLS. Nenhuma migração foi aplicada.

Teste: `python -B -X utf8 -m unittest discover -s api/tests` e
`npm --prefix site test`. As execuções integradas do painel usam PostgreSQL
temporário, incluindo autorização administrativa e escape dos dados exibidos.

## Progresso no terminal

`py api/run_scheduled_scrape.py` mostra o início da fonte, páginas encontradas
 e cada produto/variante salvo (`Salvo N/total: nome`), sem esperar a coleta
inteira terminar. Durante a chamada de IA de um item pode haver uma pausa.
O histórico em `/admin/coletas` continua ativo e os limites de tempo permanecem.
Erros brutos de banco/serviços não são publicados no terminal pelo agendador.
A alteração vale para novas execuções; processos já iniciados precisam terminar.

## Tratamento de limite de acesso (429)

A coleta Shopify respeita `Retry-After` em segundos ou data HTTP. Sem esse
cabeçalho, espera 30 e 60 segundos, com no máximo três consultas por página.
Uma espera acima de 120 segundos ou além do orçamento de espera interrompe a
coleta sem tentar antes do prazo informado. Entre páginas, aguarda de 2 a 5
segundos. A identificação usa o site e o contato reais do Bikonfig.

O terminal e o histórico agora distinguem `http_429`, `http_403`, `http_404`,
`tls_error`, `connection_error` e `invalid_json`. A assinatura
`local_rate_limited` não identifica, por si só, quem impôs a restrição.
Não há troca de IP, disfarce de navegador ou desativação de HTTPS.

Para diagnosticar UMA consulta de dois produtos, sem banco e sem IA:

```powershell
py api/http_coleta.py --url "https://pedalokos.com.br/collections/componentes"
```

Para a coleta completa, o comando continua `py api/run_scheduled_scrape.py`.
O diagnóstico não precisa de credenciais. Uma recusa persistente do servidor
continua impedindo a coleta. A atualização não garante liberação da loja.
Ainda não há retomada persistente por página: uma nova execução recomeça a
consulta da coleção. Produtos já confirmados no banco permanecem salvos.

## Importar JSON salvo no navegador

Se a coleção abre no navegador, salve a resposta JSON original com Ctrl+S
como `pedalokos-pagina1.json` na raiz do projeto. Se o navegador oferecer
opções, use o arquivo JSON original, sem formatar nem salvar como HTML.
Confirme que o arquivo começa com `{"products":` e pertence à coleção indicada.

```powershell
py -u api/scraper.py --url "https://pedalokos.com.br/collections/componentes" --arquivo-json "pedalokos-pagina1.json"
```

O modo local não consulta a loja. Ele usa a mesma classificação por IA e
salva os produtos/variantes no banco, com as mesmas regras de revisão. Exige
as dependências e credenciais de `api/.env`. Consome créditos da OpenAI.
O comando direto também registra a execução em `/admin/coletas` e compartilha
o bloqueio de concorrência com o agendador.
Uma página não equivale ao catálogo inteiro. Para páginas adicionais, salve
as respostas com `page=2`, `page=3` etc. e informe os arquivos juntos após
`--arquivo-json`, todos da mesma coleção e loja. Até 20 arquivos de 32 MB,
com até 250 produtos por arquivo. A data de modificação do arquivo serve
como referência de captura, não como confirmação de preço atual da loja.
Arquivos não informados não são buscados. O modo não resolve a recusa HTTP
da coleta automática. Confira a origem dos arquivos antes de importar.

## Revisão final do scraper

Antes de executar novas importações, confira a migração 043 e as orientações
em [scraper-final.md](scraper-final.md). O guia descreve cache, auditoria,
relatórios e os limites que ainda dependem das lojas e da IA.

## Validação local em 07/12/2026

- 71 testes Python do scraper passaram.
- 184 testes Node do site passaram.
- O ensaio integrado criou um PostgreSQL temporário com dados sintéticos e passou na migração 043, auditoria, reimportação, cache, histórico, preservação de revisão manual, concorrência e rejeição de dados antigos. O banco temporário foi removido ao final.
- Não foi iniciada coleta real, chamada à IA, acesso ao Supabase ou verificação dos secrets do GitHub. A coleta completa e a falha TLS anteriormente observada continuam pendentes de validação real.