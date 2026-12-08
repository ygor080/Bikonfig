# Scraper: operação e limites

Atualização de 07/12/2026. O código coleta ou importa produtos, classifica com
IA, valida evidências e confirma cada produto no banco. Não garante acesso às
lojas nem 100% de precisão nas categorias ou na compatibilidade das peças.

## Preparação obrigatória

1. No Supabase SQL Editor, execute **somente**
   `database/migrations/043_auditoria_scraper.sql` no banco do projeto.
   É idempotente e adiciona uma coluna, sem apagar produtos. Não execute o
   schema inteiro sobre a produção por causa desta atualização.
2. Atualize as dependências: `py -m pip install -r api/requirements.txt`.
3. Em `api/.env`, mantenha DATABASE_URL e OPENAI_API_KEY. OPENAI_MODEL é
   opcional, com padrão `gpt-4.1-mini`. Se configurar outro modelo, ele precisa
   aceitar Chat Completions e Structured Outputs com JSON Schema. Não há
   substituição silenciosa por outro modelo quando a API recusa o nome.
4. Publique as alterações do site para ver os motivos e evidências no painel.
   A leitura do painel continua compatível com um banco sem a coluna nova.
   O scraper exige a migração antes de escrever dados.

## Importação pelo arquivo que já foi salvo

Na raiz do projeto:

```powershell
py -u api/scraper.py --url "https://pedalokos.com.br/collections/componentes" --arquivo-json "pedalokos-pagina1.json"
```

Esse caminho não consulta a loja, mas usa a API OpenAI e grava no banco.
Pode informar várias páginas após --arquivo-json, todas da mesma coleção.
Uma página não comprova que o catálogo inteiro foi importado.
Para conferir só os arquivos, sem banco/IA:

```powershell
py api/importacao_json.py "pedalokos-pagina1.json"
```

## Coleta HTTP

```powershell
py api/run_scheduled_scrape.py
```

Exige COLETA_URLS_JSON. O comando direto também usa o bloqueio de execução
simultânea e registra o resultado em /admin/coletas. O subprocesso iniciado
pelo agendador aproveita o registro e o bloqueio do processo pai.
Respeita Retry-After, limita tentativas e preserva a verificação HTTPS.
Limite por fonte: 15 minutos. O comando direto de importação não tem prazo
máximo geral, mas as chamadas OpenAI têm timeout e tentativas limitadas.
O bloqueio recusa uma segunda importação/coleta enquanto outra estiver ativa.
Uma interrupção abrupta pode manter o lease até sua expiração (75 minutos).

## Revisão e falhas

- Categoria inválida, evidência ausente, conflito de variante e outras dúvidas
  recebem motivos próprios. Confira-os em /admin/revisao, junto aos trechos
  usados nas especificações. A nota de confiança é uma estimativa da IA.
- Falha da API não vira produto "outros": o produto existente fica preservado.
  Sem chave, quota, modelo ou configuração válida, a execução encerra. Falhas
  temporárias podem ser puladas, mas a execução parcial termina com erro.
- Há interrupção após três falhas técnicas consecutivas de classificação.
  O SDK limita suas próprias tentativas a duas repetições por chamada.
- Ctrl+C mantém os produtos confirmados. O comando direto gera relatório
  com estado interrompido quando consegue encerrar normalmente. Matar o
  processo à força pode deixar o último relatório incompleto.
- Arquivo mais antigo que o preço registrado é recusado, sem substituir os
  dados recentes. A data do arquivo é referência operacional de captura,
  não comprovação da data real da oferta. Não edite datas para forçar atualização.
- Correções manuais de categoria, fabricante e especificações continuam
  protegidas. A coleta não reativa ofertas desativadas automaticamente.

## Reutilização das análises

O fingerprint inclui o texto, as opções de variante, modelo e versão da
análise. Preço alterado sozinho não força nova chamada de classificação.
Uma análise com a mesma entrada é lida do banco e suas evidências são
validadas novamente. Os motivos anteriores de revisão são preservados.
Falhas técnicas não entram no cache. Para solicitar nova análise, acrescente
`--reanalisar` ao comando direto. Isso consome créditos novamente.

A reutilização reduz novas chamadas depois de uma interrupção. Não há
retomada de paginação HTTP: novas coletas ainda consultam a coleção desde
a primeira página. Não há cobrança exatamente uma vez se uma chamada à IA
terminar e o processo morrer antes de confirmar o produto no banco.

## Relatórios

Os relatórios de itens ficam em `.cache/coletas/*.json`, com salvos, revisão,
análises reaproveitadas e falhas. São incrementais e não contêm credenciais
nem mensagens brutas de serviços. No GitHub Actions, esses arquivos são
locais ao runner e não são enviados como artefatos. A análise confirmada de
cada produto também fica em products.scrape_assessment. Os registros antigos
não ganham justificativas retroativas: é necessária uma nova análise.

## Validação reproduzível

```powershell
py -B -X utf8 -m unittest discover -s api/tests
npm --prefix site test
py api/testar_scraper_local.py --confirmar-teste-local
```

O último comando exige PostgreSQL local (PG_BIN_DIR se necessário), inicia
um cluster próprio em 127.0.0.1 e usa somente dados sintéticos. Não lê
DATABASE_URL nem chama lojas ou IA. Confere migração, auditoria, cache,
reimportação, histórico, revisões manuais e recusa de snapshots antigos.
Quando termina com sucesso, remove o cluster temporário e os dados sintéticos.
Em caso de falha, mantém o diretório de diagnóstico em `.cache/scraper-selftest/`.

A aprovação dos testes não mede a taxa real de acerto da IA. Para medi-la,
classifique manualmente uma amostra representativa e compare os resultados
antes de ampliar a publicação automática. Os 92 registros antigos em
revisão não foram aprovados ou alterados por esta atualização.

Referências de integração:
- https://developers.openai.com/api/docs/models/gpt-4.1-mini
- https://developers.openai.com/api/docs/guides/structured-outputs

## Progresso dos arquivos e conferência do banco

A numeração de arquivos indica sua posição na lista de entrada. O nome real
agora acompanha a mensagem: `Arquivo 5/5: pedalokos-pagina6.json` significa
que o quinto arquivo importado é a página 6, não que a página 6 foi ignorada.
Depois da leitura, o terminal mostra consolidação, conferência no banco e o
início do processamento de cada item, antes da chamada à IA.

A conferência evita regravar identidades que já estão corretas e envia as
mudanças em lote, preservando vínculos e histórico. Essa transação limita
consultas a 30 segundos e espera por locks a 10 segundos. Erros de limite
de tempo recebem diagnóstico próprio. Novas conexões têm prazo de 10 segundos.
