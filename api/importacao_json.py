"""Leitura limitada de páginas Shopify salvas pelo operador no navegador."""
import json
from datetime import datetime, timezone
from pathlib import Path


class ImportacaoJSONError(ValueError):
    pass


def load_saved_pages(files):
    if not 1 <= len(files) <= 20:
        raise ImportacaoJSONError('Informe de 1 a 20 arquivos JSON de uma mesma coleção.')
    pages = []
    for filename in files:
        path = Path(filename)
        with path.open('rb') as stream:
            raw = stream.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            raise ImportacaoJSONError('O arquivo JSON excede 32 MB.')
        try:
            payload = json.loads(raw.decode('utf-8-sig'))
        except (ValueError, UnicodeError):
            raise ImportacaoJSONError('O arquivo deve conter JSON, não HTML da página.') from None
        products = payload.get('products') if isinstance(payload, dict) else None
        if not isinstance(products, list) or len(products) > 250:
            raise ImportacaoJSONError('Esperado um objeto com products e até 250 produtos por arquivo.')
        for product in products:
            if not isinstance(product, dict) or not isinstance(product.get('title'), str) or not isinstance(product.get('handle'), str):
                raise ImportacaoJSONError('Produto sem nome ou identificador válido no JSON.')
            if not product['handle'] or any(not (c.isalnum() or c in '_-') for c in product['handle']):
                raise ImportacaoJSONError('Identificador de produto inválido.')
            variants = product.get('variants')
            if not isinstance(variants, list) or any(not isinstance(v, dict) for v in variants):
                raise ImportacaoJSONError('Variantes inválidas no JSON.')
        pages.append({'products': products, 'file_name': path.name, 'observed_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()})
    return pages


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Confere arquivos JSON sem banco, rede ou IA.')
    parser.add_argument('arquivos', nargs='+')
    args = parser.parse_args()
    try:
        pages = load_saved_pages(args.arquivos)
    except (ImportacaoJSONError, OSError) as error:
        parser.error(str(error) if isinstance(error, ImportacaoJSONError) else 'Arquivo ausente ou sem permissão de leitura.')
    products = sum(len(page['products']) for page in pages)
    variants = sum(len(product['variants']) for page in pages for product in page['products'])
    print(json.dumps({'arquivos':len(pages),'produtos':products,'variantes_na_fonte':variants,'banco_alterado':False},ensure_ascii=True))


if __name__ == '__main__':
    main()
