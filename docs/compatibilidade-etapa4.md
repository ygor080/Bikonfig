# Compatibilidade entre componentes — etapa 4

A migração `database/migrations/044_regras_compatibilidade.sql` amplia as regras para cinco relações entre componentes:

- corrente com cassete, câmbio traseiro e trocador traseiro, comparando `velocidades`;
- cubo dianteiro com garfo e cubo traseiro com quadro, comparando `diametro_eixo`.

As verificações usam o conteúdo já existente em `products.specs`. A migração não coleta produtos, não preenche especificações e não altera preços, categorias ou ofertas. Ela somente registra regras adicionais em `compatibility_rules`; o modelo do site já aplica as regras dessa tabela ao orçamento.

Para bancos existentes ou recém-criados, aplique uma vez a migração 044 no mesmo banco PostgreSQL usado pelo site. As linhas são idempotentes. Quando um dos produtos selecionados não tiver o atributo registrado, o configurador informa dados insuficientes; não deduz valores. Resultado sem divergências significa apenas que os atributos comparados não divergiram, não que toda a montagem esteja certificada.

A relação entre componentes de transmissão segue as tabelas oficiais de compatibilidade Shimano, que indicam combinações específicas entre câmbio, cassete e corrente. A comparação pelo número de velocidades é apenas uma triagem do MVP: modelos, séries e demais parâmetros do fabricante continuam relevantes. Para eixos, o sistema exige correspondência do valor explícito normalizado e não converte padrões diferentes em equivalentes.

Referências: [SHIMANO — informações de compatibilidade](https://productinfo.shimano.com/en/compatibility); [SHIMANO — diagrama de transmissão traseira](https://productinfo.shimano.com/pdfs/product/thisyear/2026-2027_Compatibility_v029_en.pdf).
