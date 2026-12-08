-- Etapa 4: amplia verificações com atributos já armazenados em products.specs.
-- Nenhum produto ou especificação é criado ou alterado por esta migração.
BEGIN;

INSERT INTO compatibility_rules (category_a, category_b, spec_key, description) VALUES
    ('corrente', 'cassete', 'velocidades',
        'Confira se o número de velocidades informado para a corrente corresponde ao da cassete. Verificação parcial.'),
    ('corrente', 'cambio-traseiro-desviador', 'velocidades',
        'Confira se o número de velocidades informado para a corrente corresponde ao do câmbio traseiro. Verificação parcial.'),
    ('corrente', 'cambio-traseiro-trocador', 'velocidades',
        'Confira se o número de velocidades informado para a corrente corresponde ao do trocador traseiro. Verificação parcial.'),
    ('rodas-cubo-dianteiro', 'quadro-garfo', 'diametro_eixo',
        'Confira se o padrão e as medidas informadas do cubo dianteiro correspondem ao encaixe do garfo. Verificação parcial.'),
    ('rodas-cubo-traseiro', 'quadro', 'diametro_eixo',
        'Confira se o padrão e as medidas informadas do cubo traseiro correspondem ao encaixe do quadro. Verificação parcial.')
ON CONFLICT (category_a, category_b, spec_key) DO NOTHING;

COMMIT;
