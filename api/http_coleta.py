"""Consultas HTTP com espera limitada e diagnóstico sem credenciais."""
import argparse
import json
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

USER_AGENT = 'BikonfigBot/1.0 (+https://bikonfig.onrender.com; bikonfig1@gmail.com)'
ERROR_CODES = {'http_429', 'http_403', 'http_404', 'http_error', 'tls_error', 'connection_error', 'invalid_json'}


class ColetaHTTPError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def emit(event):
    print('BIKONFIG_PROGRESS ' + json.dumps(event, ensure_ascii=True), flush=True)


def retry_seconds(value, now=None):
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0, math.ceil(seconds)) if math.isfinite(seconds) else None
    except (ValueError, TypeError, OverflowError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, math.ceil((date - (now or datetime.now(timezone.utc))).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return None


def get_response(url, *, request_get=None, sleep=time.sleep, notify=emit,
                 attempts=3, max_wait=120, wait_budget=180):
    if request_get is None:
        import requests
        request_get = requests.get
    waited = 0
    for attempt in range(attempts):
        try:
            response = request_get(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'}, timeout=20)
        except Exception as error:
            # Não republicar mensagens que possam conter proxies ou credenciais.
            code = 'tls_error' if 'ssl' in type(error).__name__.lower() else 'connection_error'
            notify({'event': 'http_error', 'code': code})
            raise ColetaHTTPError(code) from None
        status = response.status_code
        if status == 429:
            headers = getattr(response, 'headers', {})
            delay = retry_seconds(headers.get('Retry-After'))
            delay = max(delay if delay is not None else 30 * 2 ** attempt, 5)
            # Só expor uma assinatura conhecida, nunca o corpo bruto da resposta.
            marker = 'local_rate_limited' if 'local_rate_limited' in getattr(response, 'text', '')[:4096] else None
            close = getattr(response, 'close', None)
            if close:
                close()
            if attempt + 1 >= attempts or delay > max_wait or waited + delay > wait_budget:
                notify({'event': 'http_error', 'code': 'http_429', 'retry_after': delay, 'marker': marker})
                raise ColetaHTTPError('http_429')
            notify({'event': 'retry', 'seconds': delay, 'attempt': attempt + 2, 'marker': marker})
            sleep(delay)
            waited += delay
            continue
        if status >= 400:
            code = {403: 'http_403', 404: 'http_404'}.get(status, 'http_error')
            notify({'event': 'http_error', 'code': code})
            close = getattr(response, 'close', None)
            if close:
                close()
            raise ColetaHTTPError(code)
        return response
    raise ColetaHTTPError('http_429')


def main():
    parser = argparse.ArgumentParser(description='Teste de uma consulta pública, sem banco e sem IA.')
    parser.add_argument('--url', required=True)
    args = parser.parse_args()
    from sites_config import get_profile
    parsed = urlparse(args.url)
    if parsed.scheme != 'https' or parsed.username or parsed.password or get_profile(parsed.netloc)['platform'] != 'shopify':
        parser.error('Use uma coleção HTTPS de loja Shopify configurada.')
    import re
    match = re.fullmatch(r'/collections/([A-Za-z0-9_-]+)/?', parsed.path)
    if not match:
        parser.error('Informe uma URL de coleção, sem products.json.')
    endpoint = f'https://{parsed.netloc}/collections/{match.group(1)}/products.json?limit=2&page=1'
    try:
        response = get_response(endpoint, attempts=1)
        try:
            products = response.json()['products']
            print(json.dumps({'status': response.status_code, 'produtos_na_amostra': len(products),
                              'nomes': [p.get('title') for p in products[:2]]}, ensure_ascii=True))
        finally:
            response.close()
        return 0
    except ColetaHTTPError as error:
        print('Diagnóstico: ' + error.code)
        return 1
    except (ValueError, KeyError, TypeError):
        print('Diagnóstico: invalid_json')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
