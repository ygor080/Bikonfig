const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { PGlite } = require('@electric-sql/pglite');
const bcrypt = require('bcryptjs');
const session = require('express-session');
const PgSession = require('connect-pg-simple')(session);
const quadro = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const pneu = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
const pendente = 'cccccccc-cccc-cccc-cccc-cccccccccccc';
const senha = 'TesteIntegrado123!';

function verificarFormularios(html) {
    const { JSDOM } = require('jsdom');
    const dom = new JSDOM(html);
    try {
        const token = dom.window.document.querySelector('meta[name="csrf-token"]').content;
        assert.match(token, /^[a-f0-9]{64}$/);
        for (const form of dom.window.document.querySelectorAll('form[method="POST"]')) {
            assert.equal(form.querySelectorAll('input[name="_csrf"]').length, 1);
            assert.equal(form.querySelector('input[name="_csrf"]').value, token);
            assert.match(form.getAttribute('action'), /^\/[a-z0-9\/-]+$/);
        }
    } finally { dom.window.close(); }
}

test('fluxos integrados com HTTP, modelos, EJS, bcrypt, PDF e PostgreSQL temporário', async t => {
    const db = new PGlite();
    const stores = [], servers = [];
    t.after(async () => {
        await Promise.all(servers.map(server => new Promise(resolve => server.close(resolve))));
        await Promise.all(stores.map(store => store.close()));
        await db.close();
    });
    // gen_random_uuid já pertence ao PostgreSQL atual; a extensão não é necessária no WASM.
    const schema = fs.readFileSync(path.join(__dirname, '../../database/schema.sql'), 'utf8')
        .replace('CREATE EXTENSION IF NOT EXISTS pgcrypto;', '');
    await db.exec(schema);
    const query = async (sql, params) => {
        if (!params || !params.length) {
            const resultados = await db.exec(sql);
            const resultado = resultados.at(-1);
            return { ...resultado, rowCount: resultado.affectedRows ?? resultado.rows.length };
        }
        const resultado = await db.query(sql, params);
        return { ...resultado, rowCount: resultado.affectedRows ?? resultado.rows.length };
    };
    const pool = { query, connect: async () => ({ query, release() {} }) };
    const bancoPath = require.resolve('../config/banco');
    const anterior = require.cache[bancoPath];
    // Única substituição: conexão do banco. Não carrega .env nem conecta a serviços externos.
    require.cache[bancoPath] = { id: bancoPath, filename: bancoPath, loaded: true, exports: { pool } };
    t.after(() => { if (anterior) require.cache[bancoPath] = anterior; else delete require.cache[bancoPath]; });
    const { criarApp } = require('../app');
    const env = { SECRET: 'segredo-exclusivo-de-testes-integrados-0123456789', NODE_ENV: 'test' };
    async function iniciar(extraEnv = {}, firebaseAuth) {
        const store = new PgSession({ pool, tableName: 'sessoes_site', createTableIfMissing: true, pruneSessionInterval: false });
        stores.push(store);
        const server = criarApp({ env: { ...env, ...extraEnv }, pool, store, firebaseAuth }).listen(0, '127.0.0.1');
        servers.push(server);
        await new Promise(resolve => server.on('listening', resolve));
        return `http://127.0.0.1:${server.address().port}`;
    }
    let base = await iniciar();
    function cliente() {
        const cookies = new Map();
        return {
            get cookie() { return [...cookies].map(([nome, valor]) => nome + '=' + valor).join('; '); },
            async pedir(url, body, method) {
                let token;
                if (body) {
                    let pagina = await this.pedir('/login');
                    if (pagina.status === 302) pagina = await this.pedir('/home');
                    token = (await pagina.text()).match(/name="csrf-token" content="([a-f0-9]+)"/)?.[1];
                    assert.ok(token, 'Página deve fornecer token CSRF');
                }
                const resposta = await fetch(base + url, { redirect: 'manual', method: method || (body ? 'POST' : 'GET'),
                    headers: { ...(this.cookie ? { cookie: this.cookie } : {}), ...(body ? { 'content-type': 'application/json', 'x-csrf-token': token } : {}) },
                    body: body ? JSON.stringify(body) : undefined });
                for (const novo of resposta.headers.getSetCookie()) {
                    const par = novo.split(';')[0]; const i = par.indexOf('=');
                    const nome = par.slice(0, i), valor = par.slice(i + 1);
                    if (valor) cookies.set(nome, valor); else cookies.delete(nome);
                }
                return resposta;
            }
        };
    }
    const dono = cliente(), outro = cliente(), admin = cliente();
    const cadastro = nome => ({ nome, email: nome + '@teste.invalid', senha, confirmarSenha: senha });
    await db.query("INSERT INTO sources (domain, name) VALUES ('loja.test', 'Loja de teste')");
    for (const [id, slug, preco, revisar] of [[quadro, 'quadro', 500, false], [pneu, 'pneus', 100, false], [pendente, 'guidao', 80, true]]) {
        await db.query(`INSERT INTO products (id, source_id, category_id, name, product_url, current_price, needs_review, in_stock, specs)
            VALUES ($1, (SELECT id FROM sources LIMIT 1), (SELECT id FROM categories WHERE slug = $2), $2, $3, $4, $5, true, '{"aro":"29"}')`,
        [id, slug, 'https://loja.test/' + slug, preco, revisar]);
    }
    let montagem;

    await t.test('verificação de publicação passa nas rotas reais sem criar conta', async () => {
        const { verificarPublicacao } = require('../scripts/verificarPublicacao');
        const resultado = await verificarPublicacao(base);
        assert.equal(resultado.aprovado, true);
        assert.equal(resultado.resultados.length, 7);
        assert.equal(Number((await db.query('SELECT COUNT(*) FROM usuarios')).rows[0].count), 0);
    });

    await t.test('diagnóstico lê estrutura e identifica migração faltante; healthz não cria sessão', async () => {
        const { verificarBanco } = require('../config/verificacaoProducao');
        assert.deepEqual((await verificarBanco(pool)).pendencias, []);
        await db.exec('BEGIN; ALTER TABLE products DROP COLUMN price_checked_at;');
        try { assert.ok((await verificarBanco(pool)).pendencias.some(p => p.includes('products.price_checked_at'))); }
        finally { await db.exec('ROLLBACK'); }
        const saude = await dono.pedir('/healthz');
        assert.equal(saude.status, 200); assert.equal(saude.headers.get('set-cookie'), null);
        assert.deepEqual(await saude.json(), { status: 'ok' });
    });

    await t.test('anônimo não acessa catálogo; assets e política de conteúdo são servidos fora da pasta site', async () => {
        const resposta = await dono.pedir('/catalogo');
        assert.equal(resposta.status, 302); assert.equal(resposta.headers.get('location'), '/login');
        const css = await dono.pedir('/css/estilo.css'); assert.equal(css.status, 200);
        assert.match(css.headers.get('content-type'), /text\/css/);
        const login = await dono.pedir('/login'); assert.match(await login.text(), /<form/);
        assert.match(login.headers.get('content-security-policy'), /script-src 'self'/);
    });
    await t.test('cadastro valida dados, grava hash e cria sessão PostgreSQL sem senha', async () => {
        const invalido = await dono.pedir('/cadastro', { ...cadastro('dono'), senha: 'fraca' });
        assert.equal(invalido.status, 200); assert.match(await invalido.text(), /A senha precisa/);
        assert.equal((await dono.pedir('/cadastro', cadastro('dono'))).status, 302);
        const { rows: [usuario] } = await db.query("SELECT * FROM usuarios WHERE nome = 'dono'");
        assert.notEqual(usuario.senha, senha); assert.equal(await bcrypt.compare(senha, usuario.senha), true);
        const { rows } = await db.query('SELECT sess FROM sessoes_site');
        assert.ok(rows.some(row => row.sess.user?.id === usuario.id));
        assert.ok(!JSON.stringify(rows).includes(senha));
        assert.ok(!JSON.stringify(rows).includes(usuario.senha));
        assert.equal((await dono.pedir('/home')).status, 200);
        const duplicado = await outro.pedir('/cadastro', cadastro('dono'));
        assert.match(await duplicado.text(), /já está em uso/);
    });
    await t.test('logout invalida cookie antigo e login exige senha correta e renova sessão', async () => {
        const antigo = dono.cookie;
        assert.equal((await dono.pedir('/logout')).status, 405);
        assert.equal((await dono.pedir('/home')).status, 200);
        assert.equal((await dono.pedir('/logout', {})).status, 302);
        const expirado = await fetch(base + '/home', { redirect: 'manual', headers: { cookie: antigo } });
        assert.equal(expirado.status, 302);
        assert.match(await (await dono.pedir('/login', { usuario: 'dono', senha: 'incorreta' })).text(), /Usuário ou senha inválidos/);
        assert.equal((await dono.pedir('/login', { usuario: 'dono', senha })).status, 302);
        assert.notEqual(dono.cookie, antigo);
        assert.equal((await dono.pedir('/catalogo')).status, 200);
        assert.match(await (await dono.pedir('/catalogo/configurador')).text(), /rascunho-configuracao.js/);
    });
    await t.test('seleção consulta catálogo e calcula duas aplicações sem aceitar preço do cliente', async () => {
        const lista = await (await dono.pedir('/catalogo/api/pecas/pneus')).json();
        assert.equal(lista[0].id, pneu);
        const itens = [{ id: pneu, posicao: 'dianteira' }, { id: pneu, posicao: 'traseira' }];
        const orcamento = await (await dono.pedir('/catalogo/api/orcamento', { itens })).json();
        assert.equal(orcamento.total, 200); assert.equal(orcamento.pecas.length, 2);
        assert.equal((await dono.pedir('/catalogo/api/orcamento', { itens: [{ id: pneu, preco: 1 }] })).status, 400);
        const vazia = await (await dono.pedir('/catalogo/api/orcamento', { itens: [] })).json(); assert.equal(vazia.total, 0);
    });
    await t.test('salva, lista, reabre e edita a mesma montagem sem duplicar o registro', async () => {
        const salva = await dono.pedir('/catalogo/api/configuracoes', { nome: 'Minha bike', itens: [{ id: quadro }] });
        assert.equal(salva.status, 200); montagem = (await salva.json()).id;
        assert.match(await (await dono.pedir('/catalogo/minhas-configuracoes')).text(), /Minha bike/);
        const edicao = { nome: 'Bike editada', tipoMontagem: 'single-speed', itens: [{ id: pneu, posicao: 'dianteira' }, { id: pneu, posicao: 'traseira' }] };
        const atualizada = await dono.pedir('/catalogo/api/configuracoes/' + montagem, edicao);
        assert.equal(atualizada.status, 200); assert.equal((await atualizada.json()).id, montagem);
        const aberta = await (await dono.pedir('/catalogo/api/configuracoes/' + montagem)).json();
        assert.equal(aberta.nome, edicao.nome); assert.equal(aberta.tipoMontagem, 'single-speed');
        assert.deepEqual(aberta.itens.map(p => ({ id: p.id, posicao: p.posicao })), edicao.itens);
        assert.equal(Number((await db.query('SELECT COUNT(*) FROM configuracoes')).rows[0].count), 1);
    });
    await t.test('outro usuário não lê, altera ou exclui a montagem e não acessa revisão', async () => {
        assert.equal((await outro.pedir('/cadastro', cadastro('outro'))).status, 302);
        assert.equal((await outro.pedir('/catalogo/api/configuracoes/' + montagem)).status, 404);
        assert.equal((await outro.pedir('/catalogo/api/configuracoes/' + montagem, { nome: 'Ataque', itens: [{ id: quadro }] })).status, 404);
        await outro.pedir('/catalogo/api/configuracoes/' + montagem + '/excluir', {});
        assert.equal((await dono.pedir('/catalogo/api/configuracoes/' + montagem)).status, 200);
        assert.equal((await outro.pedir('/admin/revisao')).status, 403);
    });
    await t.test('PDF real é exportado e peças sem estoque bloqueiam salvar e exportar', async () => {
        const pdf = await dono.pedir('/catalogo/api/pdf', { itens: [{ id: pneu, posicao: 'dianteira' }] });
        assert.equal(pdf.status, 200); assert.match(pdf.headers.get('content-type'), /application\/pdf/);
        const bytes = Buffer.from(await pdf.arrayBuffer()); assert.equal(bytes.subarray(0, 5).toString(), '%PDF-');
        assert.ok(bytes.length > 1000); assert.match(bytes.subarray(-30).toString(), /%%EOF/);
        await db.query('UPDATE products SET in_stock = false WHERE id = $1', [pneu]);
        assert.equal((await dono.pedir('/catalogo/api/pdf', { itens: [{ id: pneu }] })).status, 409);
        assert.equal((await dono.pedir('/catalogo/api/configuracoes/' + montagem, { nome: 'Sem estoque', itens: [{ id: pneu }] })).status, 409);
        const aberta = await (await dono.pedir('/catalogo/api/configuracoes/' + montagem)).json();
        assert.equal(aberta.indisponiveis.length, 2); assert.equal(aberta.nome, 'Bike editada');
        await db.query('UPDATE products SET in_stock = true WHERE id = $1', [pneu]);
    });
    await t.test('administrador revisa produto e grava autoria e especificações no banco', async () => {
        await db.query('INSERT INTO usuarios (nome, email, senha, is_admin) VALUES ($1, $2, $3, true)', ['admin', 'admin@teste.invalid', await bcrypt.hash(senha, 10)]);
        assert.equal((await admin.pedir('/login', { usuario: 'admin', senha })).status, 302);
        await db.query('UPDATE products SET scrape_assessment = $1::jsonb WHERE id = $2', [JSON.stringify({
            review_reasons: ['variant_conflict', '<script>'], result: { evidencias: { aro: 'aro 29 <script>alert(1)</script>' } }
        }), pendente]);
        const revisao = await admin.pedir('/admin/revisao');
        const htmlRevisao = await revisao.text();
        assert.equal(revisao.status, 200); verificarFormularios(htmlRevisao);
        assert.match(htmlRevisao, /Especificação conflita com a variante selecionada/);
        assert.match(htmlRevisao, /Trechos usados para extrair/);
        assert.ok(htmlRevisao.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
        assert.ok(!htmlRevisao.includes('<script>alert(1)</script>'));
        assert.equal((await admin.pedir('/admin/revisao/' + pendente + '/aprovar', { categoria: 'guidao', fabricante: 'Fabricante', specsTexto: 'aro: 29' })).status, 302);
        const { rows: [produto] } = await db.query('SELECT * FROM products WHERE id = $1', [pendente]);
        assert.equal(produto.needs_review, false); assert.equal(produto.manufacturer, 'Fabricante');
        assert.equal(produto.specs.aro, 29); assert.ok(produto.manual_reviewed_by);
    });
    await t.test('erro de FK desfaz edição no PostgreSQL e preserva nome e itens anteriores', async () => {
        const Model = require('../models/configuracaoModel');
        const antes = await Model.listarItens(montagem);
        const { rows: [usuario] } = await db.query("SELECT id FROM usuarios WHERE nome = 'dono'");
        await assert.rejects(Model.atualizar(montagem, usuario.id, 'Não persistir', [{ id: 'ffffffff-ffff-ffff-ffff-ffffffffffff' }]));
        assert.deepEqual(await Model.listarItens(montagem), antes);
        assert.equal((await Model.buscarPorId(montagem, usuario.id)).nome, 'Bike editada');
    });
    await t.test('painel de coletas exige administrador e mostra falhas e execuções sem conclusão', async () => {
        assert.equal((await outro.pedir('/admin/coletas')).status, 403);
        await db.exec(`INSERT INTO scrape_runs (target_url, started_at, status) VALUES
            ('https://loja.test/antiga', now() - interval '80 minutes', 'running');
            INSERT INTO scrape_runs (target_url, status, error_code, finished_at) VALUES
            ('<img src=x onerror=alert(1)>', 'error', 'tls_error', now());
            UPDATE products SET price_checked_at = now() WHERE id = '${quadro}';`);
        const resposta = await admin.pedir('/admin/coletas');
        assert.equal(resposta.status, 200);
        const html = await resposta.text();
        assert.match(html, /Execução sem conclusão/);
        assert.match(html, /tls_error/);
        assert.ok(html.includes('&lt;img'));
        assert.ok(!html.includes('<img src=x'));
        assert.match(html, /1 produtos\/variantes ativos consultados/);
    });
    await t.test('qualidade permite revisar aprovados e impede categoria inexistente e specs malformadas', async () => {
        const semCategoria = 'dddddddd-dddd-dddd-dddd-dddddddddddd';
        await db.query(`INSERT INTO products (id, source_id, name, product_url, current_price, needs_review)
            VALUES ($1, (SELECT id FROM sources LIMIT 1), '<img src=x onerror=alert(1)>', 'https://loja.test/sem-categoria', 10, false)`, [semCategoria]);
        assert.equal((await outro.pedir('/admin/qualidade')).status, 403);
        const qualidade = await admin.pedir('/admin/qualidade'); assert.equal(qualidade.status, 200);
        const html = await qualidade.text(); assert.match(html, /Sem categoria/); assert.ok(html.includes('&lt;img'));
        const catalogo = await (await dono.pedir('/catalogo')).text(); assert.ok(!catalogo.includes('/sem-categoria'));
        assert.equal((await admin.pedir('/admin/revisao/' + quadro)).status, 200);
        assert.equal((await admin.pedir('/admin/revisao/ffffffff-ffff-ffff-ffff-ffffffffffff')).status, 404);
        const corpo = { categoria: 'categoria-inexistente', fabricante: 'Marca', specsTexto: 'aro: 29' };
        await admin.pedir('/admin/revisao/' + semCategoria + '/aprovar', corpo);
        assert.equal((await db.query('SELECT category_id FROM products WHERE id = $1', [semCategoria])).rows[0].category_id, null);
        for (const specsTexto of ['linha sem separador', 'aro: 29\naro: 26', 'aro:', 'aro: [29']) {
            const resposta = await admin.pedir('/admin/revisao/' + semCategoria + '/aprovar', { ...corpo, categoria: 'quadro', specsTexto });
            assert.ok(decodeURIComponent(resposta.headers.get('location')).includes('Especificações inválidas'));
            assert.equal((await db.query('SELECT category_id FROM products WHERE id = $1', [semCategoria])).rows[0].category_id, null);
        }
        await admin.pedir('/admin/revisao/' + semCategoria + '/aprovar', { ...corpo, categoria: 'quadro' });
        assert.ok((await db.query('SELECT category_id FROM products WHERE id = $1', [semCategoria])).rows[0].category_id);
        await db.query('UPDATE products SET duplicate_of = $1 WHERE id = $2', [quadro, semCategoria]);
        const duplicata = await admin.pedir('/admin/revisao/' + semCategoria + '/aprovar', { ...corpo, categoria: 'pneus' });
        assert.ok(decodeURIComponent(duplicata.headers.get('location')).includes('duplicata'));
    });
    await t.test('ações reais sem CSRF são rejeitadas e formulários incluem token da sessão', async () => {
        for (const caminho of ['/login', '/cadastro', '/logout', '/catalogo/api/orcamento', '/catalogo/api/pdf',
            '/catalogo/api/configuracoes', '/catalogo/api/configuracoes/' + montagem,
            '/catalogo/api/configuracoes/' + montagem + '/excluir', '/admin/revisao/' + pendente + '/aprovar',
            '/admin/revisao/' + pendente + '/rejeitar']) {
            const res = await fetch(base + caminho, { method: 'POST', headers: { cookie: dono.cookie, 'content-type': 'application/json' }, body: '{}' });
            assert.equal(res.status, 403, caminho); assert.equal((await res.json()).codigo, 'CSRF_INVALIDO');
        }
        assert.equal((await dono.pedir('/home')).status, 200);
        assert.equal((await (await dono.pedir('/catalogo/api/configuracoes/' + montagem)).json()).nome, 'Bike editada');
        for (const [clienteAtual, caminho] of [[dono, '/home'], [dono, '/catalogo/minhas-configuracoes'], [admin, '/admin/revisao']]) {
            const html = await (await clienteAtual.pedir(caminho)).text();
            verificarFormularios(html);
            const token = html.match(/name="csrf-token" content="([a-f0-9]+)"/)[1];
            assert.ok(html.includes('action="/logout"'));
            for (const campo of html.matchAll(/name="_csrf" value="([^"]*)"/g)) assert.equal(campo[1], token);
            assert.ok(!html.includes('href="/logout"'));
        }
    });
    await t.test('sessão persiste em nova instância do app e dono exclui montagem com seus itens', async () => {
        base = await iniciar();
        assert.equal((await dono.pedir('/home')).status, 200);
        await dono.pedir('/catalogo/api/configuracoes/' + montagem + '/excluir', {});
        assert.equal((await dono.pedir('/catalogo/api/configuracoes/' + montagem)).status, 404);
        assert.equal(Number((await db.query('SELECT COUNT(*) FROM configuracao_itens')).rows[0].count), 0);
    });
    await t.test('rejeitar desativa oferta preservando montagem, item e histórico de preços', async () => {
        const Model = require('../models/configuracaoModel');
        const donoId = (await db.query("SELECT id FROM usuarios WHERE nome = 'dono'")).rows[0].id;
        const salva = await Model.salvar(donoId, 'Preservar', [{ id: quadro }]);
        await db.query('INSERT INTO price_history (product_id, price) VALUES ($1, 500)', [quadro]);
        await admin.pedir('/admin/revisao/' + quadro + '/rejeitar', {});
        assert.equal((await db.query('SELECT is_active FROM products WHERE id = $1', [quadro])).rows[0].is_active, false);
        assert.equal((await Model.listarItens(salva.id)).length, 1);
        assert.equal((await db.query('SELECT COUNT(*) FROM price_history WHERE product_id = $1', [quadro])).rows[0].count, 1);
        const aberta = await (await dono.pedir('/catalogo/api/configuracoes/' + salva.id)).json();
        assert.equal(aberta.indisponiveis[0].id, quadro);
    });
    await t.test('catálogo pagina busca em 24 ofertas, sem repetir variantes e sem carregar imagens abaixo da dobra imediatamente', async () => {
        await db.exec(`INSERT INTO products (source_id, category_id, name, product_url, current_price, needs_review, in_stock, sku)
            SELECT (SELECT id FROM sources LIMIT 1), (SELECT id FROM categories WHERE slug = 'quadro'),
                'Produto paginado ' || lpad(g::text, 3, '0'), 'https://loja.test/paginada/' || g, 10, false, true, 'PAG-ETAPA27'
            FROM generate_series(1, 53) AS g`);
        const { JSDOM } = require('jsdom');
        const ids = [];
        for (let pagina = 1; pagina <= 3; pagina++) {
            const resposta = await dono.pedir('/catalogo?busca=PAG-ETAPA27&pagina=' + pagina);
            assert.equal(resposta.status, 200);
            const dom = new JSDOM(await resposta.text());
            try {
                const d = dom.window.document;
                assert.equal(d.querySelectorAll('.produto-card').length, pagina < 3 ? 24 : 5);
                for (const link of d.querySelectorAll('.produto-card a')) ids.push(new URL(link.getAttribute('href'), 'https://bikonfig.test').searchParams.get('produto'));
                assert.equal(d.querySelectorAll('img[loading="eager"]').length, 3);
                assert.equal(d.querySelectorAll('img[loading="lazy"]').length, pagina < 3 ? 21 : 2);
                assert.equal(d.querySelector('input[name="busca"]').value, 'PAG-ETAPA27');
                if (pagina < 3) assert.ok(d.querySelector('a[rel="next"]').getAttribute('href').includes('busca=PAG-ETAPA27'));
            } finally { dom.window.close(); }
        }
        assert.equal(ids.length, 53); assert.equal(new Set(ids).size, 53);
        const fim = await dono.pedir('/catalogo?busca=PAG-ETAPA27&pagina=99');
        assert.equal(fim.status, 302); assert.match(fim.headers.get('location'), /pagina=3.*busca=PAG-ETAPA27/);
        const vazio = await dono.pedir('/catalogo?busca=INEXISTENTE-ETAPA27');
        assert.match(await vazio.text(), /Nenhuma peça encontrada/);
        for (const pagina of ['0', '-1', '1.5', 'abc', '10001', '01', '1&pagina=2']) {
            assert.equal((await dono.pedir('/catalogo?pagina=' + pagina)).status, 400);
        }
    });
    await t.test('preparação Firebase preserva IDs, montagens, login e impede reassociar identidades', async () => {
        const migracao = fs.readFileSync(path.join(__dirname, '../../database/migrations/031_vinculos_firebase.sql'), 'utf8');
        await db.exec(migracao); await db.exec(migracao);
        const Identidade = require('../models/identidadeFirebaseModel');
        const { verificarVinculos } = require('../config/verificacaoFirebase');
        const donoId = (await db.query("SELECT id FROM usuarios WHERE nome = 'dono'")).rows[0].id;
        const outroId = (await db.query("SELECT id FROM usuarios WHERE nome = 'outro'")).rows[0].id;
        const antes = (await db.query('SELECT COUNT(*) AS total FROM configuracoes WHERE usuario_id = $1', [donoId])).rows[0].total;
        assert.equal(await Identidade.vincular(donoId, 'bikonfig-test', donoId), true);
        assert.equal(await Identidade.vincular(donoId, 'bikonfig-test', donoId), true);
        assert.equal(await Identidade.vincular(outroId, 'bikonfig-test', donoId), false);
        assert.equal(await Identidade.vincular(donoId, 'bikonfig-test', 'outra-identidade'), false);
        const usuario = await Identidade.buscar('bikonfig-test', donoId);
        assert.equal(usuario.id, donoId); assert.equal(usuario.isAdmin, false); assert.ok(!Object.hasOwn(usuario, 'senha'));
        assert.equal(await Identidade.buscar('bikonfig-prod', donoId), null);
        assert.equal((await require('../models/usuarioModel').validarLogin('dono', senha)).id, donoId);
        assert.equal((await db.query('SELECT COUNT(*) AS total FROM configuracoes WHERE usuario_id = $1', [donoId])).rows[0].total, antes);
        assert.equal((await db.query("SELECT relrowsecurity FROM pg_class WHERE relname='usuarios_identidades'")).rows[0].relrowsecurity, true);
        const diagnostico = await verificarVinculos(pool);
        assert.deepEqual(diagnostico.pendencias, []); assert.ok(Number(diagnostico.resumo.com_bcrypt) >= 2);
    });
    await t.test('rotas de e-mail Firebase e migração foram removidas', async () => {
        for (const rota of ['/auth/firebase/session', '/auth/firebase/register', '/auth/firebase/link']) assert.equal((await cliente().pedir(rota, { idToken: 'token' })).status, 404);
        assert.equal((await cliente().pedir('/migrar-conta')).status, 404);
    });
    await t.test('cadastro Firebase cria usuário sem senha utilizável, é idempotente e não associa e-mails antigos', async () => {
        const Identidade = require('../models/identidadeFirebaseModel');
        const novo = await Identidade.cadastrar('bikonfig-test', 'uid-novo', 'Novo Firebase', 'novo-firebase@teste.com');
        assert.equal(novo.isAdmin, false);
        assert.equal((await Identidade.buscar('bikonfig-test', 'uid-novo')).id, novo.id);
        const hash = (await db.query('SELECT senha FROM usuarios WHERE id = $1', [novo.id])).rows[0].senha;
        assert.equal(await bcrypt.compare(senha, hash), false);
        const repetido = await Identidade.cadastrar('bikonfig-test', 'uid-novo', 'Outro nome', 'outro-email@teste.com');
        assert.equal(repetido.id, novo.id); assert.equal(repetido.nome, 'Novo Firebase');
        const dono = (await db.query("SELECT id, email FROM usuarios WHERE nome = 'dono'")).rows[0];
        for (const [uid, nome, email] of [['uid-conflito-email', 'Livre', dono.email], ['uid-conflito-nome', 'dono', 'livre@teste.com']]) {
            await assert.rejects(Identidade.cadastrar('bikonfig-test', uid, nome, email), { code: 'CADASTRO_CONFLITO' });
            assert.equal(await Identidade.buscar('bikonfig-test', uid), null);
        }
        assert.equal((await db.query('SELECT COUNT(*) AS n FROM usuarios WHERE nome = $1', ['Livre'])).rows[0].n, 0);
        assert.equal((await require('../models/usuarioModel').validarLogin('dono', senha)).id, dono.id);
        await db.exec(`CREATE FUNCTION rejeitar_vinculo_teste() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'falha controlada do banco'; END $$;
            CREATE TRIGGER falha_vinculo_teste BEFORE INSERT ON usuarios_identidades
            FOR EACH ROW EXECUTE FUNCTION rejeitar_vinculo_teste()`);
        try {
            await assert.rejects(Identidade.cadastrar('bikonfig-test', 'uid-falha', 'Sem orfao', 'sem-orfao@teste.com'));
            assert.equal((await db.query('SELECT COUNT(*) AS n FROM usuarios WHERE nome = $1', ['Sem orfao'])).rows[0].n, 0);
            assert.equal(await Identidade.buscar('bikonfig-test', 'uid-falha'), null);
        } finally {
            await db.exec('DROP TRIGGER falha_vinculo_teste ON usuarios_identidades; DROP FUNCTION rejeitar_vinculo_teste()');
        }
    });

    await t.test('interface Firebase ativa mantém acesso legado, erros de formulário e CSP restrita', async () => {
        const claimsGoogle = { uid: 'uid-google-integrado', sub: 'uid-google-integrado', aud: 'bikonfig-test',
            iss: 'https://securetoken.google.com/bikonfig-test', auth_time: Math.floor(Date.now() / 1000),
            firebase: { sign_in_provider: 'google.com' }, email_verified: true, email: 'google-integrado@teste.com', name: 'Pessoa Google' };
        const sdk = { verifyIdToken: async () => claimsGoogle, createSessionCookie: async () => 'cookie-google-integrado',
            verifySessionCookie: async () => ({ ...claimsGoogle, iss: 'https://session.firebase.google.com/bikonfig-test' }) };
        base = await iniciar({ FIREBASE_ENABLED: 'true', FIREBASE_WEB_ENABLED: 'true', FIREBASE_PROJECT_ID: 'bikonfig-test',
            FIREBASE_WEB_API_KEY: 'AIza-chave-publica-de-testes-123456789', FIREBASE_AUTH_DOMAIN: 'bikonfig-test.firebaseapp.com',
            FIREBASE_WEB_APP_ID: '1:123456:web:abcdef', FIREBASE_AUTHORIZED_DOMAINS_JSON: '["localhost"]' }, sdk);
        const visitante = cliente();
        const recuperacao = await visitante.pedir('/recuperar-senha');
        assert.equal(recuperacao.status, 200);
        const recuperarHtml = await recuperacao.text();
        assert.match(recuperarHtml, /ainda não está disponível/);
        assert.ok(!recuperarHtml.includes('firebase-auth.bundle.js'));
        verificarFormularios(recuperarHtml);
        const semCsrf = await fetch(base + '/recuperar-senha', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' });
        assert.equal(semCsrf.status, 403);
        assert.equal((await visitante.pedir('/recuperar-senha', { email: 'nao-enviar@teste.com' })).status, 503);
        const pagina = await visitante.pedir('/login'), html = await pagina.text();
        assert.match(html, /name="usuario"/); assert.match(html, /action="\/login"/);
        assert.match(html, /firebase-auth.bundle.js/); assert.ok(!html.includes('legado=1'));
        const csp = pagina.headers.get('content-security-policy');
        assert.match(csp, /connect-src 'self' https:\/\/identitytoolkit.googleapis.com https:\/\/securetoken.googleapis.com https:\/\/bikonfig-test.firebaseapp.com;/);
        assert.match(csp, /script-src 'self' https:\/\/apis.google.com;/); assert.ok(!csp.includes('unsafe-inline'));
        const legado = await (await visitante.pedir('/login?legado=1')).text();
        assert.match(legado, /name="usuario"/); assert.match(legado, /action="\/login"/);
        assert.ok(legado.includes('firebase-auth.bundle.js'));
        const erro = await (await visitante.pedir('/login?legado=1', { usuario: 'dono', senha: 'incorreta' })).text();
        assert.match(erro, /Usuário ou senha inválidos/);
        assert.match(erro, /href="\/cadastro"/);
        assert.match(html, /id="entrarGoogle"/);
        assert.ok(!html.includes('Acessar com e-mail pelo Firebase'));
        assert.ok(!html.includes('migrar-conta'));
        for (const rota of ['/auth/firebase/session', '/auth/firebase/register', '/auth/firebase/link']) assert.equal((await cliente().pedir(rota, { idToken: 'token' })).status, 404);
        assert.equal((await cliente().pedir('/migrar-conta')).status, 404);

        assert.match(csp, /frame-src https:\/\/bikonfig-test.firebaseapp.com;/);
        const google = cliente();
        assert.equal((await google.pedir('/auth/firebase/google', { idToken: 'token-google' })).status, 200);
        assert.equal((await google.pedir('/home')).status, 200);
        const identidade = await require('../models/identidadeFirebaseModel').buscar('bikonfig-test', claimsGoogle.uid);
        assert.equal(identidade.email, claimsGoogle.email); assert.equal(identidade.isAdmin, false);
        const quantidade = (await db.query('SELECT COUNT(*) AS total FROM usuarios')).rows[0].total;
        assert.equal((await google.pedir('/auth/firebase/google', { idToken: 'token-google' })).status, 200);
        assert.equal((await db.query('SELECT COUNT(*) AS total FROM usuarios')).rows[0].total, quantidade);
        assert.equal((await google.pedir('/admin/revisao')).status, 403);
        const antigo = (await db.query("SELECT email FROM usuarios WHERE nome = 'dono'")).rows[0];
        const anterior = { ...claimsGoogle };
        Object.assign(claimsGoogle, { uid: 'uid-google-conflito', sub: 'uid-google-conflito', email: antigo.email });
        try {
            const conflitoGoogle = cliente();
            assert.equal((await conflitoGoogle.pedir('/auth/firebase/google', { idToken: 'token-conflito' })).status, 409);
            assert.equal(await require('../models/identidadeFirebaseModel').buscar('bikonfig-test', 'uid-google-conflito'), null);
            const local = (await db.query("SELECT id, email FROM usuarios WHERE nome = 'outro'")).rows[0];
            Object.assign(claimsGoogle, { uid: 'uid-conflito-local', sub: 'uid-conflito-local', email: local.email });
            const conflitoLocal = await cliente().pedir('/auth/firebase/google', { idToken: 'token-local' });
            assert.equal(conflitoLocal.status, 409); assert.equal((await conflitoLocal.json()).codigo, 'CONTA_LOCAL_EXISTENTE');
            assert.equal(await require('../models/identidadeFirebaseModel').buscar('bikonfig-test', 'uid-conflito-local'), null);
            assert.equal((await require('../models/usuarioModel').validarLogin('outro', senha)).id, local.id);
            assert.equal((await db.query('SELECT COUNT(*) AS total FROM usuarios')).rows[0].total, quantidade);
        } finally { Object.assign(claimsGoogle, anterior); }
        const { rows: [salvaGoogle] } = await db.query('INSERT INTO configuracoes (usuario_id, nome) VALUES ($1, $2) RETURNING id', [identidade.id, 'Montagem Google preservada']);
        const cookieAnterior = google.cookie;
        assert.equal((await google.pedir('/logout', {})).status, 302);
        assert.equal((await fetch(base + '/home', { redirect: 'manual', headers: { cookie: cookieAnterior } })).status, 302);
        assert.equal((await google.pedir('/home')).status, 302);
        assert.equal((await google.pedir('/auth/firebase/google', { idToken: 'novo-token-google' })).status, 200);
        assert.equal((await require('../models/identidadeFirebaseModel').buscar('bikonfig-test', claimsGoogle.uid)).id, identidade.id);
        assert.equal((await db.query('SELECT usuario_id FROM configuracoes WHERE id = $1', [salvaGoogle.id])).rows[0].usuario_id, identidade.id);
    });


    await t.test('recuperação local usa link único, fila cifrada, expiração e invalida sessões antigas', async () => {
        const migracao = fs.readFileSync(path.join(__dirname, '../../database/migrations/038_recuperacao_senha.sql'), 'utf8');
        await db.exec(migracao); await db.exec(migracao);
        const recuperacaoEnv = { ...env, RECUPERACAO_SENHA_ENABLED: 'true', PUBLIC_BASE_URL: 'https://bikonfig.test', RESEND_API_KEY: 'chave-apenas-teste', EMAIL_FROM: 'login@bikonfig.test' };
        base = await iniciar(recuperacaoEnv);
        const antigo = cliente(), publico = cliente();
        assert.equal((await antigo.pedir('/login', { usuario: 'outro', senha })).status, 302);
        const email = (await db.query("SELECT email FROM usuarios WHERE nome='outro'")).rows[0].email;
        const resposta = await publico.pedir('/recuperar-senha', { email });
        assert.equal(resposta.status, 200); assert.match(await resposta.text(), /Se houver uma conta/);
        assert.match(await (await publico.pedir('/recuperar-senha', { email: 'inexistente@teste.com' })).text(), /Se houver uma conta/);
        await publico.pedir('/recuperar-senha', { email });
        assert.equal((await db.query('SELECT COUNT(*) AS n FROM recuperacoes_senha')).rows[0].n, 1);
        const dadosFila = (await db.query('SELECT * FROM recuperacoes_senha')).rows[0];
        assert.ok(!dadosFila.email_payload.includes(email));
        let mensagem;
        await require('../services/emailRecuperacao').processarEmails({ pool, env: recuperacaoEnv, consultar: async (url, opcoes) => {
            assert.equal(url, 'https://api.resend.com/emails'); mensagem = JSON.parse(opcoes.body); return { ok: true };
        } });
        const token = mensagem.text.match(/redefinir-senha#([a-f0-9]{64})/)[1];
        assert.notEqual(dadosFila.token_hash, token);
        const nova = 'SenhaNovaLocal123!';
        assert.equal((await publico.pedir('/redefinir-senha', { token, senha: nova, confirmarSenha: nova })).status, 200);
        assert.equal((await antigo.pedir('/home')).status, 302);
        assert.equal(await require('../models/usuarioModel').validarLogin('outro', senha), null);
        assert.ok(await require('../models/usuarioModel').validarLogin('outro', nova));
        assert.equal((await publico.pedir('/redefinir-senha', { token, senha: nova, confirmarSenha: nova })).status, 400);
        const model = require('../models/recuperacaoSenhaModel').criarRecuperacaoModel(pool, require('../config/recuperacaoSenha').configuracao(recuperacaoEnv));
        await db.query("UPDATE recuperacoes_senha SET criado_em=now()-interval '2 minutes'");
        await model.solicitar(email);
        await db.query("UPDATE recuperacoes_senha SET expira_em=now()-interval '1 minute' WHERE usado_em IS NULL");
        const expirada = (await db.query('SELECT email_payload FROM recuperacoes_senha WHERE usado_em IS NULL')).rows[0];
        const payload = require('../config/recuperacaoSenha').decifrar(expirada.email_payload, require('../config/recuperacaoSenha').configuracao(recuperacaoEnv).key);
        assert.equal(await model.redefinir(payload.link.split('#')[1], nova), false);
    });

    await t.test('montagem repetida não duplica e versão antiga não sobrescreve edição recente', async () => {
        base=await iniciar();
        await db.query('INSERT INTO usuarios(nome,email,senha) VALUES($1,$2,$3)',['montagens41','montagens41@teste.com',await bcrypt.hash(senha,10)]);
        const c=cliente(); await c.pedir('/login',{usuario:'montagens41',senha});
        const itens=[{id:pneu,posicao:'dianteira'},{id:pneu,posicao:'traseira'}];
        const body={nome:'Bike 41',tipoMontagem:'single-speed',itens,chaveCriacao:'41414141-4141-4141-8141-414141414141'};
        const primeira=await c.pedir('/catalogo/api/configuracoes',body); assert.equal(primeira.status,200); const salva=await primeira.json();
        const repetida=await (await c.pedir('/catalogo/api/configuracoes',body)).json(); assert.equal(repetida.id,salva.id);
        const aberta=await (await c.pedir('/catalogo/api/configuracoes/'+salva.id)).json(); assert.equal(aberta.itens.length,2); assert.equal(aberta.tipoMontagem,'single-speed');
        assert.match(aberta.versao,/^[a-f0-9]{64}$/);
        const editada={nome:'Bike atualizada',itens,tipoMontagem:'com-marchas',versao:aberta.versao};
        assert.equal((await c.pedir('/catalogo/api/configuracoes/'+salva.id,editada)).status,200);
        const conflito=await c.pedir('/catalogo/api/configuracoes/'+salva.id,{...editada,nome:'Aba antiga'});
        assert.equal(conflito.status,409); assert.equal((await conflito.json()).codigo,'CONFIGURACAO_CONFLITO');
        assert.equal((await (await c.pedir('/catalogo/api/configuracoes/'+salva.id)).json()).nome,'Bike atualizada');
        assert.equal((await c.pedir('/catalogo/api/configuracoes',{...body,nome:'Conteúdo diferente'})).status,409);
        assert.equal((await db.query('SELECT COUNT(*) AS n FROM configuracoes WHERE id=$1',[salva.id])).rows[0].n,1);
    });

    await t.test('privacidade pública oferece contato e requisições têm identificador sem ecoar dados do cliente', async () => {
        const resposta=await fetch(base+'/privacidade?token=NAO_LOGAR',{headers:{'x-request-id':'NAO_ECOAR'}});
        assert.equal(resposta.status,200); assert.equal(resposta.headers.get('set-cookie'),null); assert.match(resposta.headers.get('x-request-id'),/^[a-f0-9-]{36}$/);
        const html=await resposta.text(); assert.match(html,/bikonfig1@gmail.com/); assert.ok(!html.includes('NAO_LOGAR')); assert.ok(!html.includes('NAO_ECOAR'));
    });

});
