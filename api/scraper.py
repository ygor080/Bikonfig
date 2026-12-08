"""
Bikonfig: coleta produtos de uma loja parceira, salva o dado bruto
(staging), categoriza via IA e persiste no PostgreSQL já com histórico
de preço -- e também serve a API que o front-end consome.

Scraper e API vivem no mesmo arquivo por pedido explícito: rode o
scraper como script (linha de comando) ou suba a API com uvicorn, os
dois importam o mesmo módulo.

Suporta duas estratégias de coleta, escolhidas pelo campo "platform" em
sites_config.py:

- "shopify": usa o endpoint JSON público que qualquer loja Shopify expõe
  (/collections/<handle>/products.json), com paginação automática. Não
  precisa de seletor CSS. Funciona igual em qualquer loja Shopify, não só
  na configurada de exemplo.

- "custom_html": faz scraping de HTML com seletores CSS configurados em
  sites_config.py. Usado para lojas que não são Shopify.

IMPORTANTE:
- Só rode contra domínios que autorizaram a coleta (ver conversa/README).
- Adicione o perfil da loja em sites_config.py antes de usar.

Instalação:
    pip install -r requirements.txt

Variáveis de ambiente necessárias (definidas no .env):
    DATABASE_URL="postgresql://user:pass@localhost:5432/bikonfig"
    OPENAI_API_KEY="sua-chave-aqui"

Uso -- coletar produtos (CLI):
    python scraper.py --url "https://loja-parceira-exemplo.com/categoria/mtb"
    python scraper.py --url "https://pedalokos.com.br/collections/componentes"

Uso -- subir a API pro front-end:
    uvicorn scraper:app --reload --port 8000
"""

import argparse
import os
import json
from datetime import datetime, timezone
import re
import time
import random
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlencode
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

import db
from importacao_json import load_saved_pages, ImportacaoJSONError
from sites_config import get_profile
from ai_categorizer import categorize_product, CONFIDENCE_THRESHOLD, MODEL_NAME, CATEGORIAS_VALIDAS
from spec_evidence import validate_categorization
from classificacao import CategorizationError, AI_ERROR_CODES, input_fingerprint, assessment
from relatorio_coleta import RunReport
from run_scheduled_scrape import run_manual
from product_identity import normalize_product_url, deduplicate_products
from http_coleta import get_response, ColetaHTTPError, USER_AGENT
from product_context import prepare_product_context

load_dotenv()

MIN_DELAY = 2.0
MAX_DELAY = 5.0
SHOPIFY_PAGE_SIZE = 250

def robots_allows(url: str) -> bool:
    return True

def parse_price(raw_text: str) -> float | None:
    """Converte texto de preço no formato brasileiro (ex: 'R$ 1.234,56') para float."""
    if not raw_text:
        return None
    cleaned = (
        raw_text.strip()
        .replace("R$", "")
        .replace(".", "")
        .replace(",", ".")
        .strip()
    )
    try:
        return float(cleaned)
    except ValueError:
        return None

def parse_shopify_price(raw_price) -> float | None:
    """
    A API JSON do Shopify já devolve o preço como string decimal simples
    (ex: '229.90', sem 'R$' e sem separador de milhar) -- não usa o mesmo
    formato do texto raspado em HTML, então precisa de um parser à parte.
    """
    if raw_price in (None, ""):
        return None
    try:
        return float(raw_price)
    except (TypeError, ValueError):
        return None

def fetch_html(url: str, requires_js: bool) -> str:
    if requires_js:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(user_agent=USER_AGENT)
            page.goto(url, wait_until="networkidle")
            html = page.content()
            browser.close()
            return html
    else:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
        resp.raise_for_status()
        return resp.text

def collect_products_shopify(url: str, profile: dict | None = None, saved_pages=None) -> list[dict]:
    """
    Coleta TODOS os produtos de uma coleção Shopify usando o endpoint JSON
    público, paginando automaticamente até a API devolver uma lista vazia.

    Funciona para qualquer loja Shopify -- não é específico da Pedalokos.
    Aceita a mesma URL de coleção que você usaria no navegador, ex:
    https://qualquerloja.com.br/collections/componentes
    """
    profile = profile or {}
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"

    match = re.search(r"/collections/([^/?]+)", parsed.path)
    if not match:
        raise ValueError(
            f"Não encontrei o nome da coleção em '{url}'. "
            f"Use uma URL de coleção, ex: https://loja.com/collections/componentes"
        )
    handle = match.group(1)

    products = []
    page = 1

    while True:
        if page > 100:
            raise RuntimeError("pagination_limit")
        json_url = (
            f"{base}/collections/{handle}/products.json"
            f"?limit={SHOPIFY_PAGE_SIZE}&page={page}"
        )
        if saved_pages is not None:
            if page > len(saved_pages):
                break
            batch = saved_pages[page - 1]['products']
            price_observed_at = saved_pages[page - 1]['observed_at']
        else:
            resp = get_response(json_url, request_get=requests.get)
            try:
                batch = resp.json().get("products", [])
                if not isinstance(batch, list):
                    raise ValueError()
            except (ValueError, AttributeError):
                raise ColetaHTTPError("invalid_json") from None
            finally:
                close = getattr(resp, 'close', None)
                if close:
                    close()
            price_observed_at = datetime.now(timezone.utc).isoformat()
        if not batch:
            break

        for prod in batch:
            variants = prod.get("variants") or []
            if not variants:
                continue
            images = prod.get("images") or []
            technical_attributes = {key: prod.get(field) for key, field in (profile.get("technical_attribute_fields") or {}).items()
                                    if prod.get(field) is not None}
            for variant in variants:
                variant_id = variant.get("id")
                if variant_id is None or isinstance(variant_id, bool) or not str(variant_id).strip():
                    # Sem ID não é possível preservar a identidade desta opção.
                    continue
                variant_id = str(variant_id)
                options = {}
                for index, option in enumerate(prod.get("options") or [], 1):
                    option_name = option.get("name") if isinstance(option, dict) else str(option)
                    value = variant.get(f"option{index}")
                    if option_name and value is not None:
                        options[option_name] = str(value)
                variant_title = (variant.get("title") or " / ".join(options.values())).strip()
                default_variant = variant_title.lower() == "default title"
                if default_variant:
                    variant_title = ""
                    options = {}
                if not variant_title and not default_variant:
                    variant_title = f"Variação {variant_id}"
                name = (prod.get("title") or "").strip()
                if not name or not prod.get("handle"):
                    continue
                image_url = next((img.get("src") for img in images
                    if variant.get("image_id") is not None and str(img.get("id")) == str(variant["image_id"])), None)
                image_url = image_url or (images[0].get("src") if images else None)
                products.append({
                    **prepare_product_context(prod.get("body_html") or '', technical_attributes, options),
                    "name": name + (" — " + variant_title if variant_title else ""),
                    "external_product_id": str(prod["id"]) if prod.get("id") is not None else None,
                    "external_variant_id": variant_id,
                    "sku": variant.get("sku") or None,
                    "variant_title": variant_title or None,
                    "variant_options": options,
                    # "vendor" pode identificar o lojista. Só usar após verificar
                    # que o campo representa o fabricante nesta fonte específica.
                    "manufacturer": prod.get(profile["manufacturer_field"]) if profile.get("manufacturer_field") else None,
                    "raw_price_text": variant.get("price") or "",
                    "price": parse_shopify_price(variant.get("price")),
                    "price_observed_at": price_observed_at,
                    "in_stock": variant.get("available") if isinstance(variant.get("available"), bool) else None,
                    "image_url": image_url,
                    "product_url": normalize_product_url(f"{base}/products/{prod['handle']}?{urlencode({'variant': variant_id})}"),
                })

        event = {"event":"page", "page":page, "total":len(products)}
        if saved_pages is not None:
            file_name = saved_pages[page - 1].get('file_name', f'arquivo {page}')
            event.update(file_name=file_name, files_total=len(saved_pages))
            print(f"Arquivo {page}/{len(saved_pages)}: {file_name} (+{len(batch)} produtos; {len(products)} variantes acumuladas)",flush=True)
        else:
            print(f"Página HTTP {page}: +{len(batch)} produtos ({len(products)} variantes acumuladas)",flush=True)
        print('BIKONFIG_PROGRESS ' + json.dumps(event), flush=True)

        if saved_pages is None and len(batch) < SHOPIFY_PAGE_SIZE:
            break

        page += 1
        if saved_pages is None:
            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

    return deduplicate_products(products)

def collect_products_custom_html(url: str, profile: dict) -> list[dict]:
    """Coleta produtos via scraping de HTML + seletores CSS (lojas não-Shopify)."""
    html = fetch_html(url, profile.get("requires_js", False))
    price_observed_at = datetime.now(timezone.utc).isoformat()
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(profile["product_card"])

    products = []
    detail_cache = {}
    for card in cards:
        name_el = card.select_one(profile["name"])
        price_el = card.select_one(profile["price"])
        image_el = card.select_one(profile["image"])
        link_el = card.select_one(profile["link"])
        manufacturer_el = card.select_one(profile["manufacturer"]) if profile.get("manufacturer") else None
        availability = profile.get("availability") or {}
        available_el = card.select_one(availability["in_stock"]) if availability.get("in_stock") else None
        unavailable_el = card.select_one(availability["out_of_stock"]) if availability.get("out_of_stock") else None
        # Somente um marcador explícito e não contraditório confirma o estado.
        in_stock = None
        if available_el is not None and unavailable_el is None:
            in_stock = True
        elif unavailable_el is not None and available_el is None:
            in_stock = False

        if not (name_el and link_el):
            continue

        name = name_el.get_text(strip=True)
        raw_price_text = price_el.get_text(strip=True) if price_el else ""
        product_url = normalize_product_url(urljoin(url, link_el.get("href", "")))
        image_url = urljoin(url, image_el.get("src", "")) if image_el else None
        metadata = {}
        for field in ["external_product_id", "external_variant_id", "sku", "variant_title"]:
            element = card.select_one(profile[field]) if profile.get(field) else None
            metadata[field] = element.get_text(" ", strip=True) or None if element is not None else None
        metadata["variant_options"] = {}
        for option_name, selector in (profile.get("variant_options") or {}).items():
            element = card.select_one(selector)
            if element is not None:
                metadata["variant_options"][option_name] = element.get_text(" ", strip=True)
        if not metadata["variant_title"] and metadata["variant_options"]:
            metadata["variant_title"] = " / ".join(metadata["variant_options"].values())
        if not metadata["variant_title"] and metadata["external_variant_id"]:
            metadata["variant_title"] = "Variação " + metadata["external_variant_id"]
        if metadata["variant_title"]:
            name += " — " + metadata["variant_title"]

        description_el = card.select_one(profile["description"]) if profile.get("description") else None
        description = description_el.get_text(' ', strip=True) if description_el is not None else ''
        technical = {}
        for key, selector in (profile.get('technical_attributes') or {}).items():
            element = card.select_one(selector)
            if element is not None:
                technical[key] = element.get_text(' ', strip=True)
        detail_failed = False
        detail_profile = profile.get('detail_page')
        if detail_profile:
            # As páginas de detalhe só são consultadas quando configuradas e na mesma loja.
            destination = urlparse(product_url)
            origin = urlparse(normalize_product_url(url))
            if (destination.scheme, destination.netloc) != (origin.scheme, origin.netloc):
                detail_failed = True
            else:
                if product_url not in detail_cache:
                    try:
                        time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
                        detail_cache[product_url] = BeautifulSoup(fetch_html(product_url,
                            detail_profile.get('requires_js', profile.get('requires_js', False))), 'html.parser')
                    except Exception as erro:
                        print(f'[Aviso] Falha ao coletar descrição de {product_url}: {erro}')
                        detail_cache[product_url] = None
                detail = detail_cache[product_url]
                if detail is None:
                    detail_failed = True
                else:
                    element = detail.select_one(detail_profile['description']) if detail_profile.get('description') else None
                    if element is not None:
                        description += ' ' + element.get_text(' ', strip=True)
                    for key, selector in (detail_profile.get('technical_attributes') or {}).items():
                        element = detail.select_one(selector)
                        if element is not None:
                            value = element.get_text(' ', strip=True)
                            if key in technical and technical[key] != value:
                                detail_failed = True
                            else:
                                technical[key] = value
        context = prepare_product_context(description, technical, metadata['variant_options'])
        context['context_incomplete'] = context['context_incomplete'] or detail_failed

        products.append({
            **metadata,
            **context,
            "name": name,
            "manufacturer": manufacturer_el.get_text(" ", strip=True) if manufacturer_el else None,
            "raw_price_text": raw_price_text,
            "price": parse_price(raw_price_text),
            "price_observed_at": price_observed_at,
            "in_stock": in_stock,
            "image_url": image_url,
            "product_url": product_url,
        })

    return deduplicate_products(products)

def scrape_and_store(url: str, json_files=None, reanalyze=False) -> int:
    domain = urlparse(url).netloc
    profile = get_profile(domain)
    platform = profile.get("platform", "custom_html")
    saved_pages = None
    if json_files is not None:
        if platform != 'shopify':
            raise ValueError('A importação JSON aceita somente perfis Shopify.')
        saved_pages = load_saved_pages(json_files)
        print('Importação local: somente os arquivos informados, sem consultar a loja.', flush=True)
    elif not robots_allows(url):
        raise PermissionError('Coleta não autorizada para esta origem.')

    conn = db.get_connection()
    report = RunReport(domain, 'arquivo' if saved_pages is not None else 'http')
    status = 'failed'
    try:
        db.ensure_scraper_schema(conn)
        if platform == 'shopify':
            print(f"Lendo produtos Shopify: {domain}", flush=True)
            raw_products = (collect_products_shopify(url, profile, saved_pages=saved_pages)
                            if saved_pages is not None else collect_products_shopify(url, profile))
        elif platform == 'custom_html':
            raw_products = collect_products_custom_html(url, profile)
        else:
            raise ValueError('Plataforma de coleta não suportada.')
        print('BIKONFIG_PROGRESS ' + json.dumps({'event':'phase','phase':'consolidating'}),flush=True)
        print('Leitura dos arquivos/páginas concluída. Consolidando variantes...',flush=True)
        raw_products = deduplicate_products(raw_products)
        if not raw_products:
            raise RuntimeError('empty_collection')
        print(f"{len(raw_products)} variantes únicas. Conferindo identidades no banco...",flush=True)
        print('BIKONFIG_PROGRESS ' + json.dumps({'event':'phase','phase':'database_check'}),flush=True)
        source_id = db.get_or_create_source(conn, domain, profile['display_name'])
        existing_conflicts = db.reconcile_product_urls(conn, source_id)
        print('Conferência concluída. Iniciando classificação e gravação dos itens...',flush=True)
        print('BIKONFIG_PROGRESS ' + json.dumps({'event':'phase','phase':'classifying'}),flush=True)
        saved_count, failures, consecutive_failures = 0, 0, 0
        for item_index, item in enumerate(raw_products, 1):
            name = item['name']
            if not name:
                continue
            print(f"Processando {item_index}/{len(raw_products)}: {name[:100]}",flush=True)
            print('BIKONFIG_PROGRESS ' + json.dumps({'event':'processing','count':item_index,'total':len(raw_products),'name':name[:100]}),flush=True)
            db.save_raw_scrape(conn, source_id, item['product_url'], name,
                item['raw_price_text'], item['image_url'], raw_description=item.get('description',''),
                raw_attributes=item.get('technical_attributes') or {}, raw_variant_options=item.get('variant_options') or {})
            fingerprint = input_fingerprint(item, MODEL_NAME)
            cached = None if reanalyze else db.get_cached_assessment(conn, source_id,
                item['product_url'], item.get('external_variant_id'), fingerprint)
            try:
                if cached and isinstance(cached.get('result'), dict):
                    context = prepare_product_context(item.get('description',''),item.get('technical_attributes'),item.get('variant_options'))
                    ai_result = validate_categorization(cached['result'], name, context, CATEGORIAS_VALIDAS)
                    ai_result['review_reasons'] = sorted(set(ai_result.get('review_reasons',[])) | set(cached['result'].get('review_reasons',[])))
                    ai_result['requires_review'] = bool(ai_result.get('requires_review') or cached['result'].get('requires_review'))
                else:
                    ai_result = categorize_product(name, description=item.get('description',''),
                        technical_attributes=item.get('technical_attributes') or {}, variant_options=item.get('variant_options') or {})
            except CategorizationError as error:
                failures += 1
                consecutive_failures += 1
                report.item(name, 'error', [error.code])
                print('BIKONFIG_PROGRESS ' + json.dumps({'event':'item_error','code':error.code}), flush=True)
                if error.fatal or consecutive_failures >= 3:
                    raise RuntimeError(error.code) from None
                continue
            consecutive_failures = 0
            diagnostic = assessment(item, ai_result, MODEL_NAME, fingerprint,
                bool(item.get('identity_conflict') or item['product_url'] in existing_conflicts))
            needs_review = bool(diagnostic['review_reasons'] or ai_result.get('requires_review'))
            db.upsert_product(conn, source_id=source_id, name=name, product_url=item['product_url'],
                image_url=item['image_url'], price=item['price'], price_observed_at=item.get('price_observed_at'),
                category_slug=ai_result['categoria'], specs=ai_result['specs'], ai_confidence=ai_result['confianca'],
                needs_review=needs_review, is_optional=ai_result['opcional'], manufacturer=item.get('manufacturer'),
                in_stock=item.get('in_stock'), external_product_id=item.get('external_product_id'),
                external_variant_id=item.get('external_variant_id'), sku=item.get('sku'), variant_title=item.get('variant_title'),
                variant_options=item.get('variant_options'), scrape_assessment=diagnostic,
                force_review=bool(item.get('identity_conflict') or item['product_url'] in existing_conflicts))
            needs_review = bool(diagnostic['review_reasons'] or ai_result.get('requires_review'))
            saved_count += 1
            report.item(name, 'review' if needs_review else 'saved', diagnostic['review_reasons'], bool(cached))
            print('BIKONFIG_PROGRESS ' + json.dumps({'event':'saved','name':name,'count':saved_count,
                'total':len(raw_products),'review_reasons':diagnostic['review_reasons'],'cached':bool(cached)}), flush=True)
        print(f"Resumo: {saved_count} salvos, {report.data['review']} para revisão, {failures} falhas de IA.", flush=True)
        if failures:
            status = 'partial'
            raise RuntimeError('classification_partial')
        status = 'success'
        return saved_count
    except KeyboardInterrupt:
        status = 'interrupted'
        print('Interrompido. Os produtos já confirmados permanecem salvos.', flush=True)
        raise
    finally:
        try:
            conn.close()
        finally:
            try:
                report.finish(status)
            except OSError:
                print('Não foi possível gravar o relatório local.', flush=True)

app = FastAPI(title="Bikonfig API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/products")
def get_products():
    """Busca produtos do banco para exibir no front-end."""
    conn = db.get_connection()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                p.id,
                p.name,
                p.manufacturer,
                p.external_product_id, p.external_variant_id, p.sku, p.variant_title, p.variant_options,
                p.is_active,
                p.in_stock,
                p.stock_checked_at,
                to_jsonb(p)->>'price_checked_at' AS price_checked_at,
                p.current_price,
                p.image_url,
                COALESCE(p.canonical_url, p.product_url) AS product_url,
                p.specs,
                p.ai_confidence,
                p.needs_review,
                p.is_optional,
                s.name AS source_name,
                c.slug AS category_slug,
                c.name AS category_name,
                parent.slug AS category_parent_slug
            FROM products p
            JOIN sources s ON p.source_id = s.id
            LEFT JOIN categories c ON p.category_id = c.id
            LEFT JOIN categories parent ON c.parent_id = parent.id
            WHERE p.is_active = true AND p.duplicate_of IS NULL AND p.needs_review = false AND p.category_id IS NOT NULL AND p.current_price > 0
            ORDER BY p.created_at DESC
        """)
        products = cur.fetchall()
    conn.close()

    formatted = []
    for p in products:
        formatted.append({
            "id": str(p["id"]),
            "name": p["name"],
            "manufacturer": p["manufacturer"],
            "external_product_id": p.get("external_product_id"),
            "external_variant_id": p.get("external_variant_id"),
            "sku": p.get("sku"),
            "variant_title": p.get("variant_title"),
            "variant_options": p.get("variant_options") or {},
            "is_active": p["is_active"],
            "in_stock": p["in_stock"],
            "stock_checked_at": p["stock_checked_at"].isoformat() if p["stock_checked_at"] else None,
            "price_checked_at": str(p['price_checked_at']) if p.get('price_checked_at') else None,
            "current_price": float(p["current_price"]) if p["current_price"] else None,
            "image_url": p["image_url"],
            "product_url": p["product_url"],
            "specs": p["specs"],
            "ai_confidence": p["ai_confidence"],
            "needs_review": p["needs_review"],
            "is_optional": p["is_optional"],
            "source_name": p["source_name"],
            "category_slug": p["category_slug"],
            "category_name": p["category_name"],
            "category_parent_slug": p["category_parent_slug"],
        })
    return formatted

@app.get("/api/categories")
def get_categories():
    """
    Árvore de categorias (topo + subcategorias). É isso que o front usa
    pra saber que 'cambio-traseiro' tem 'cambio-traseiro-desviador',
    'cambio-traseiro-trocador' e 'cambio-traseiro-cabo' como filhos, e
    montar o filtro expansível.
    """
    conn = db.get_connection()
    tree = db.get_categories_tree(conn)
    conn.close()
    return tree

@app.get("/api/compatibility-rules")
def get_compatibility_rules():
    """Regras usadas pelo front pra avisar sobre peças incompatíveis."""
    conn = db.get_connection()
    rules = db.get_compatibility_rules(conn)
    conn.close()
    return rules

@app.get("/api/health")
def health_check():
    """Endpoint simples pra checar se a API e o banco estão de pé."""
    try:
        conn = db.get_connection()
        conn.close()
        return {"status": "ok", "database": "connected"}
    except Exception as e:
        return {"status": "error", "database": str(e)}

def main():
    parser = argparse.ArgumentParser(description="Scraper multi-site do Bikonfig")
    parser.add_argument("--url", required=True, help="URL da página/coleção de produtos")
    parser.add_argument("--arquivo-json", nargs="+", help="Páginas JSON salvas no navegador, todas da coleção indicada em --url")
    parser.add_argument("--reanalisar", action="store_true", help="Ignora análises anteriores e chama a IA novamente")
    args = parser.parse_args()

    args.url = normalize_product_url(args.url)
    get_profile(urlparse(args.url).netloc)
    print(f"Coletando: {args.url}")
    try:
        collect = lambda: scrape_and_store(args.url, json_files=args.arquivo_json, reanalyze=args.reanalisar)
        count = collect() if os.environ.get('BIKONFIG_PARENT_RUN') == '1' else run_manual(args.url, collect, db)
    except ImportacaoJSONError as error:
        parser.error(str(error))
    except (FileNotFoundError, PermissionError):
        if args.arquivo_json:
            parser.error("Arquivo não encontrado ou sem permissão de leitura. Confira o caminho do JSON.")
        raise
    print(f"\n{count} produtos processados e salvos no PostgreSQL.")
    print('BIKONFIG_RESULT ' + json.dumps({'products': count}))

    time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

if __name__ == "__main__":
    try:
        main()
    except ColetaHTTPError as error:
        print("BIKONFIG_ERROR " + json.dumps({"code": error.code}), flush=True)
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as error:
        known = AI_ERROR_CODES | {'schema_043_required','classification_partial','empty_collection','stale_source_data','pagination_limit','scrape_busy','database_timeout','database_busy'}
        database_codes = {'57014':'database_timeout','55P03':'database_busy'}
        code = database_codes.get(getattr(error,'sqlstate',None)) or (str(error) if str(error) in known else 'scraper_failed')
        print('BIKONFIG_ERROR ' + json.dumps({'code':code}),flush=True)
        if code in ('database_timeout','database_busy'):
            print('O banco excedeu o tempo de consulta ou está ocupado. Nenhuma espera indefinida será mantida.',flush=True)
        if code == 'scrape_busy':
            print('Já existe uma coleta ou importação em andamento. Aguarde sua conclusão.',flush=True)
        if code == 'schema_043_required':
            print('Execute database/migrations/043_auditoria_scraper.sql antes da coleta.',flush=True)
        raise SystemExit(1)
