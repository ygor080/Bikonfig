"""
Camada de persistência no PostgreSQL.

Usa psycopg (v3). Instale com: pip install "psycopg[binary]"

Configuração via variável de ambiente:
    export DATABASE_URL="postgresql://usuario:senha@localhost:5432/bikonfig"
"""

import os
import json
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from product_identity import normalize_product_url

def get_connection():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "Variável de ambiente DATABASE_URL não definida. "
            "Ex: export DATABASE_URL='postgresql://user:pass@localhost:5432/bikonfig'"
        )
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=10)

def get_or_create_source(conn, domain: str, display_name: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sources (domain, name)
            VALUES (%s, %s)
            ON CONFLICT (domain) DO UPDATE SET name = EXCLUDED.name
            RETURNING id
            """,
            (domain, display_name),
        )
        row = cur.fetchone()
        conn.commit()
        return row["id"]

def save_raw_scrape(conn, source_id: int, product_url: str, raw_name: str,
                     raw_price_text: str, raw_image_url: str | None,
                     raw_html_snippet: str = "", raw_description: str = "",
                     raw_attributes: dict | None = None, raw_variant_options: dict | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO raw_scrapes
                (source_id, product_url, raw_name, raw_price_text,
                 raw_image_url, raw_html_snippet, raw_description, raw_attributes, raw_variant_options)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
            """,
            (source_id, product_url, raw_name, raw_price_text,
             raw_image_url, raw_html_snippet, raw_description,
             json.dumps(raw_attributes or {}), json.dumps(raw_variant_options or {})),
        )
    conn.commit()

def get_category_id(conn, slug: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM categories WHERE slug = %s", (slug,))
        row = cur.fetchone()
        return row["id"] if row else None

def get_categories_tree(conn) -> list[dict]:
    """
    Devolve as categorias já organizadas em árvore (topo + filhos), pra
    a API expor pronto pro front expandir "câmbio dianteiro" e ver as
    subcategorias dele, por exemplo.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT id, slug, name, parent_id FROM categories ORDER BY parent_id NULLS FIRST, name")
        rows = cur.fetchall()

    by_id = {row["id"]: {**row, "children": []} for row in rows}
    tree = []
    for row in rows:
        node = by_id[row["id"]]
        if row["parent_id"] is None:
            tree.append(node)
        else:
            parent = by_id.get(row["parent_id"])
            if parent:
                parent["children"].append(node)
    return tree

def get_compatibility_rules(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT category_a, category_b, spec_key, description FROM compatibility_rules")
        return cur.fetchall()

def upsert_product(
    conn,
    source_id: int,
    name: str,
    product_url: str,
    image_url: str | None,
    price: float | None,
    category_slug: str | None,
    specs: dict,
    ai_confidence: float | None,
    needs_review: bool,
    is_optional: bool = False,
    manufacturer: str | None = None,
    in_stock: bool | None = None,
    external_product_id: str | None = None,
    external_variant_id: str | None = None,
    sku: str | None = None,
    variant_title: str | None = None,
    variant_options: dict | None = None,
    force_review: bool = False,
    price_observed_at: str | None = None,
    scrape_assessment: dict | None = None,
) -> str:
    """
    Insere ou atualiza um produto. Se o preço mudou em relação ao que já
    está salvo, também grava uma linha em price_history (é isso que
    alimenta o "vigia de preço").

    Retorna o UUID do produto.
    """
    product_url = normalize_product_url(product_url)
    import math
    try:
        price = float(price) if price is not None and not isinstance(price, bool) else None
        valid_price = price is not None and math.isfinite(price) and price > 0
    except (TypeError, ValueError, OverflowError):
        valid_price = False
    if not valid_price:
        price = None
    external_product_id = str(external_product_id) if external_product_id is not None else None
    external_variant_id = str(external_variant_id) if external_variant_id is not None else None
    sku = sku.strip() if isinstance(sku, str) and sku.strip() else None
    variant_title = variant_title.strip() if isinstance(variant_title, str) and variant_title.strip() else None
    variant_options = variant_options if isinstance(variant_options, dict) else {}
    manufacturer = " ".join(manufacturer.split()) if isinstance(manufacturer, str) else None
    manufacturer = manufacturer or None
    # Ausência de evidência não deve ser convertida em "sem estoque".
    in_stock = in_stock if isinstance(in_stock, bool) else None
    category_id = get_category_id(conn, category_slug) if category_slug else None

    if scrape_assessment is not None:
        json.dumps(scrape_assessment, allow_nan=False)
        if not category_id:
            needs_review = True
            scrape_assessment['review_reasons'] = sorted(set(scrape_assessment.get('review_reasons', [])) | {'missing_category'})

    with conn.cursor() as cur:
        # Serializa recoletas da mesma identidade, inclusive por URLs com rastreamento.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{source_id}:{external_variant_id or product_url}",))
        cur.execute(
            """SELECT id, current_price, price_checked_at, specs, specs_manually_reviewed FROM products
               WHERE source_id = %s AND duplicate_of IS NULL AND (
                   (%s::text IS NOT NULL AND external_variant_id = %s)
                   OR (%s::text IS NULL AND (canonical_url = %s OR product_url = %s)
                       AND external_variant_id IS NULL))
               ORDER BY (external_variant_id = %s) DESC NULLS LAST, (product_url = %s) DESC, created_at, id LIMIT 1""",
            (source_id, external_variant_id, external_variant_id, external_variant_id, product_url, product_url, external_variant_id, product_url),
        )
        existing = cur.fetchone()

        if existing:
            product_id = existing["id"]
            if price_observed_at and existing.get('price_checked_at'):
                incoming = datetime.fromisoformat(str(price_observed_at).replace('Z', '+00:00'))
                previous = existing['price_checked_at']
                previous = datetime.fromisoformat(str(previous).replace('Z', '+00:00')) if not isinstance(previous, datetime) else previous
                if incoming < previous:
                    raise RuntimeError('stale_source_data')
            # Dados antigos não desaparecem silenciosamente nem permanecem confirmados
            # quando a nova extração deixa de sustentá-los. A revisão decide o destino.
            old_specs = existing.get('specs') or {}
            if not existing.get('specs_manually_reviewed', False) and isinstance(old_specs, dict) and any(key not in specs for key in old_specs):
                needs_review = True
                if scrape_assessment is not None:
                    scrape_assessment['review_reasons'] = sorted(set(scrape_assessment.get('review_reasons', [])) | {'old_specs_unconfirmed'})
            price_changed = (
                price is not None
                and (existing["current_price"] is None or float(existing["current_price"]) != float(price))
            )
            cur.execute(
                """
                UPDATE products
                SET name = %s, image_url = %s, current_price = %s,
                    price_checked_at = CASE WHEN %s THEN COALESCE(%s::timestamptz, now()) ELSE NULL END,
                    product_url = CASE WHEN EXISTS (
                        SELECT 1 FROM products other WHERE other.source_id = products.source_id
                        AND other.id <> products.id AND other.product_url = %s
                    ) THEN product_url ELSE %s END, canonical_url = %s,
                    external_product_id = COALESCE(%s, external_product_id),
                    external_variant_id = COALESCE(%s, external_variant_id),
                    sku = %s, variant_title = %s, variant_options = %s::jsonb,
                    category_id = CASE WHEN category_manually_reviewed THEN category_id ELSE COALESCE(%s, category_id) END,
                    specs = CASE WHEN specs_manually_reviewed THEN specs ELSE specs || %s::jsonb END,
                    ai_confidence = COALESCE(%s, ai_confidence),
                    needs_review = CASE WHEN %s THEN true
                        WHEN category_manually_reviewed AND specs_manually_reviewed AND manufacturer_manually_reviewed THEN needs_review
                        ELSE %s END,
                    is_optional = %s,
                    in_stock = %s,
                    stock_checked_at = now(),
                    manufacturer = CASE WHEN manufacturer_manually_reviewed THEN manufacturer ELSE COALESCE(%s, manufacturer) END,
                    updated_at = now()
                WHERE id = %s
                """,
                (name, image_url, price, valid_price, price_observed_at, product_url, product_url, product_url, external_product_id, external_variant_id,
                 sku, variant_title, json.dumps(variant_options), category_id, json.dumps(specs),
                 ai_confidence, bool(force_review), needs_review, is_optional, in_stock, manufacturer, product_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO products
                    (source_id, category_id, name, product_url, image_url,
                     price_checked_at, canonical_url, external_product_id, external_variant_id, sku, variant_title, variant_options,
                     current_price, specs, ai_confidence, needs_review, is_optional, in_stock, manufacturer, stock_checked_at)
                VALUES (%s, %s, %s, %s, %s, CASE WHEN %s THEN COALESCE(%s::timestamptz, now()) ELSE NULL END, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s, %s, %s, now())
                RETURNING id
                """,
                (source_id, category_id, name, product_url, image_url, valid_price, price_observed_at,
                 product_url, external_product_id, external_variant_id, sku, variant_title, json.dumps(variant_options),
                 price, json.dumps(specs), ai_confidence, needs_review, is_optional, in_stock, manufacturer),
            )
            product_id = cur.fetchone()["id"]
            price_changed = price is not None

        if external_variant_id is not None:
            # Oferta antiga sem variante não identifica qual opção foi salva.
            # Encaminha para revisão em vez de atribuir uma opção arbitrária ou apagar dados.
            from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
            parsed = urlsplit(product_url)
            base_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                urlencode([(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "variant"]), ""))
            cur.execute("""UPDATE products SET needs_review = true
                           WHERE source_id = %s AND id <> %s AND external_variant_id IS NULL
                           AND (canonical_url = %s OR product_url = %s)""",
                        (source_id, product_id, base_url, base_url))

        if scrape_assessment is not None:
            # Mesma transação do produto: análise e dados sempre confirmados juntos.
            cur.execute("UPDATE products SET scrape_assessment = %s::jsonb, stock_checked_at = COALESCE(%s::timestamptz, now()) WHERE id = %s",
                        (json.dumps(scrape_assessment, allow_nan=False), price_observed_at, product_id))

        if price_changed:
            cur.execute(
                "INSERT INTO price_history (product_id, price) VALUES (%s, %s)",
                (product_id, price),
            )

    conn.commit()
    return str(product_id)


def reconcile_product_urls(conn, source_id: int) -> set[str]:
    """Normaliza identidades antigas sem excluir produtos, itens salvos ou histórico."""
    with conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '30s'", None)
        cur.execute("SET LOCAL lock_timeout = '10s'", None)
        cur.execute("SELECT id, product_url, canonical_url, duplicate_of, needs_review, name, external_variant_id FROM products WHERE source_id = %s ORDER BY created_at, id", (source_id,))
        groups = {}
        for row in cur.fetchall():
            try:
                canonical = normalize_product_url(row["product_url"])
            except (ValueError, TypeError, AttributeError):
                continue
            # Variantes explícitas distintas nunca são agrupadas só por compartilhar URL.
            groups.setdefault((canonical, row.get("external_variant_id")), []).append(row)
        conflicts = set()
        updates = []
        for (canonical, _variant), rows in groups.items():
            rows.sort(key=lambda row: row["product_url"] != canonical)
            different_names = len({row["name"] for row in rows}) > 1
            if different_names:
                conflicts.add(canonical)
            for index, row in enumerate(rows):
                duplicate = rows[0]['id'] if index > 0 else None
                review = index > 0 or different_names
                if (row.get('canonical_url') != canonical or row.get('duplicate_of') != duplicate
                        or review and row.get('needs_review') is not True):
                    updates.append((canonical, duplicate, review, row['id']))
        if updates:
            # psycopg envia o lote em pipeline, evitando uma viagem de rede por produto.
            cur.executemany("""UPDATE products SET canonical_url = %s, duplicate_of = %s,
                            needs_review = CASE WHEN %s THEN true ELSE needs_review END WHERE id = %s""", updates)
    conn.commit()
    return conflicts


def ensure_scraper_schema(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'products' AND column_name = 'scrape_assessment') AS ready")
        ready = cur.fetchone()['ready']
    conn.commit()
    if not ready:
        raise RuntimeError('schema_043_required')


def get_cached_assessment(conn, source_id, product_url, variant_id, fingerprint):
    with conn.cursor() as cur:
        cur.execute("""SELECT scrape_assessment FROM products WHERE source_id = %s AND duplicate_of IS NULL
                    AND ((%s::text IS NOT NULL AND external_variant_id = %s)
                      OR (%s::text IS NULL AND COALESCE(canonical_url, product_url) = %s AND external_variant_id IS NULL))
                    AND scrape_assessment->>'fingerprint' = %s ORDER BY updated_at DESC LIMIT 1""",
                    (source_id, variant_id, variant_id, variant_id, product_url, fingerprint))
        row = cur.fetchone()
    # Libera a transação de leitura antes de uma eventual chamada externa.
    conn.commit()
    return row['scrape_assessment'] if row else None
