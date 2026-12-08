"""Uma execução finita da coleta, adequada a cron/GitHub Actions.

Não inicia agendadores dentro do servidor web. Sem chaves ou alvos, falha
antes de importar a coleta, acessar o banco ou chamar a IA.
"""
import json
import os
import subprocess
import sys
import time
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse

from product_identity import normalize_product_url
from sites_config import get_profile
from http_coleta import ERROR_CODES
from classificacao import AI_ERROR_CODES
ERROR_CODES = ERROR_CODES | AI_ERROR_CODES | {"schema_043_required", "classification_partial", "stale_source_data", "pagination_limit", "scrape_busy", "database_timeout", "database_busy"}

API_DIR = Path(__file__).resolve().parent
LOCK_KEY = 'bikonfig:scheduled-scrape'


def load_targets(raw):
    targets = json.loads(raw or '[]')
    if not isinstance(targets, list) or not 1 <= len(targets) <= 20:
        raise ValueError('COLETA_URLS_JSON deve conter uma lista com 1 a 20 URLs.')
    result = []
    for target in targets:
        if not isinstance(target, str):
            raise ValueError('Cada alvo de coleta deve ser uma URL.')
        target = normalize_product_url(target)
        get_profile(urlparse(target).netloc)
        if target not in result:
            result.append(target)
    return result


class RunLedger:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self, owner):
        with self.conn.cursor() as cur:
            # Lease com expiração funciona também com pool de transações do Supabase.
            cur.execute('''INSERT INTO scrape_job_locks (job_key, owner, expires_at)
                           VALUES (%s, %s, now() + interval '75 minutes')
                           ON CONFLICT (job_key) DO UPDATE SET owner = EXCLUDED.owner,
                               expires_at = EXCLUDED.expires_at
                           WHERE scrape_job_locks.expires_at <= now() RETURNING owner''', (LOCK_KEY, owner))
            return cur.fetchone() is not None

    def release(self, owner):
        with self.conn.cursor() as cur:
            cur.execute('DELETE FROM scrape_job_locks WHERE job_key = %s AND owner = %s', (LOCK_KEY, owner))

    def start(self, target):
        with self.conn.cursor() as cur:
            cur.execute('INSERT INTO scrape_runs (target_url) VALUES (%s) RETURNING id', (target,))
            return cur.fetchone()['id']

    def finish(self, run_id, status, products=None, error_code=None):
        with self.conn.cursor() as cur:
            cur.execute('''UPDATE scrape_runs SET finished_at = now(), status = %s,
                           products_processed = %s, error_code = %s WHERE id = %s''',
                        (status, products, error_code, run_id))


def collect_source(target, timeout):
    command = [sys.executable, '-u', str(API_DIR / 'scraper.py'), '--url', target]
    print(f"Iniciando coleta: {urlparse(target).hostname}", flush=True)
    lines = []
    failure_code = None
    expired = threading.Event()
    # Somente eventos explícitos de progresso são publicados; erros brutos ficam privados.
    with subprocess.Popen(command, cwd=str(API_DIR), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
                          errors='replace', env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'BIKONFIG_PARENT_RUN': '1'}) as child:
        def stop():
            if child.poll() is not None:
                return
            expired.set()
            try:
                child.kill()
            except OSError:
                pass
        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
        try:
            for line in child.stdout:
                if line.startswith('BIKONFIG_RESULT '):
                    lines = [line]
                elif line.startswith('BIKONFIG_ERROR '):
                    try:
                        code = json.loads(line.split(' ', 1)[1]).get('code')
                        if code in ERROR_CODES:
                            failure_code = code
                    except (ValueError, TypeError, AttributeError):
                        pass
                elif line.startswith('BIKONFIG_PROGRESS '):
                    try:
                        event = json.loads(line.split(' ', 1)[1])
                        if event.get('event') == 'phase':
                            phases = {'consolidating':'Consolidando variantes...', 'database_check':'Conferindo identidades no banco...', 'classifying':'Iniciando classificação e gravação...'}
                            if event.get('phase') in phases:
                                print(phases[event['phase']],flush=True)
                        elif event.get('event') == 'processing':
                            name = ''.join(c for c in str(event['name'])[:100] if c.isprintable())
                            print(f"Processando {int(event['count'])}/{int(event['total'])}: {name}",flush=True)
                        elif event.get('event') == 'summary':
                            print(f"Resumo dos itens: {int(event['saved'])} salvos, {int(event['review'])} para revisão, {int(event['failures'])} falhas. Relatório em .cache/coletas.",flush=True)
                        elif event.get('event') == 'item_error' and event.get('code') in AI_ERROR_CODES:
                            print('Falha de IA no item: ' + event['code'],flush=True)
                        elif event.get('event') == 'retry':
                            print(f"HTTP 429: aguardando {int(event['seconds'])}s para a tentativa {int(event['attempt'])}/3.", flush=True)
                            if event.get('marker') == 'local_rate_limited':
                                print('Resposta: local_rate_limited (origem da restrição ainda não confirmada).', flush=True)
                        elif event.get('event') == 'http_error' and event.get('code') in ERROR_CODES:
                            print('Diagnóstico HTTP: ' + event['code'], flush=True)
                            if event.get('retry_after') is not None:
                                print(f"Aguardar pelo menos {int(event['retry_after'])}s antes de nova consulta.", flush=True)
                        elif event.get('event') == 'page':
                            if event.get('file_name'):
                                file_name = ''.join(c for c in str(event['file_name'])[:150] if c.isprintable())
                                print(f"Arquivo {int(event['page'])}/{int(event['files_total'])}: {file_name} ({int(event['total'])} variantes acumuladas)",flush=True)
                            else:
                                print(f"Página {int(event['page'])}: {int(event['total'])} variantes encontradas",flush=True)
                        elif event.get('event') == 'saved':
                            name = ''.join(c for c in str(event['name'])[:100] if c.isprintable())
                            print(f"Salvo {int(event['count'])}/{int(event['total'])}: {name}", flush=True)
                            reasons = event.get('review_reasons', [])
                            if isinstance(reasons,list) and reasons:
                                print('  Revisão: ' + ', '.join(r for r in reasons if isinstance(r,str) and r.replace('_','').isalnum())[:400],flush=True)
                            if event.get('cached') is True:
                                print('  Análise anterior reaproveitada.',flush=True)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        pass
            child.wait()
        finally:
            timer.cancel()
            if child.poll() is None:
                child.kill()
                child.wait()
        if expired.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        if child.returncode:
            raise RuntimeError(failure_code or 'scraper_failed')
    if not lines:
        raise ValueError('missing_result')
    count = json.loads(lines[-1].split(' ', 1)[1])['products']
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError('invalid_result')
    # Uma listagem vazia não comprova uma atualização bem-sucedida de preços.
    if count == 0:
        raise ValueError('empty_collection')
    return count


def run_targets(targets, collect, ledger, timeout=900, budget=2700, clock=time.monotonic, report=None):
    deadline = clock() + budget
    failed = False
    for target in targets:
        run_id = ledger.start(target)
        remaining = int(deadline - clock())
        if remaining <= 0:
            ledger.finish(run_id, 'error', error_code='budget_exhausted')
            if report is not None:
                report.append({'fonte': urlparse(target).hostname, 'status': 'error', 'codigo': 'budget_exhausted'})
            failed = True
            continue
        try:
            count = collect(target, min(timeout, remaining))
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                raise ValueError('invalid_result')
            ledger.finish(run_id, 'success', products=count)
            if report is not None:
                report.append({'fonte': urlparse(target).hostname, 'status': 'success', 'produtos': count})
            print(f'Coleta concluída: {target} ({count} produtos/variantes)', flush=True)
        except KeyboardInterrupt:
            ledger.finish(run_id, 'error', error_code='interrupted')
            print('Coleta interrompida pelo operador; itens confirmados foram preservados.',flush=True)
            raise
        except subprocess.TimeoutExpired:
            ledger.finish(run_id, 'error', error_code='timeout')
            print('Coleta interrompida: limite de tempo atingido.', flush=True)
            if report is not None:
                report.append({'fonte': urlparse(target).hostname, 'status': 'error', 'codigo': 'timeout'})
            failed = True
        except Exception as error:
            known_errors = {'scraper_failed', 'missing_result', 'invalid_result', 'empty_collection'} | ERROR_CODES
            code = str(error) if str(error) in known_errors else type(error).__name__
            ledger.finish(run_id, 'error', error_code=code)
            print(f'Coleta falhou: {code}. Consulte /admin/coletas.', flush=True)
            if report is not None:
                report.append({'fonte': urlparse(target).hostname, 'status': 'error', 'codigo': code})
            failed = True
        # Itens gravados antes de uma falha continuam no banco; falha não informa zero itens.
    return 1 if failed else 0


def run_manual(target, collect, database):
    """O comando direto compartilha lease e histórico com o agendador."""
    conn = database.get_connection()
    conn.autocommit = True
    ledger = RunLedger(conn)
    owner, acquired, run_id = str(uuid.uuid4()), False, None
    try:
        database.ensure_scraper_schema(conn)
        acquired = ledger.acquire(owner)
        if not acquired:
            raise RuntimeError('scrape_busy')
        run_id = ledger.start(target)
        try:
            count = collect()
            if isinstance(count,bool) or not isinstance(count,int) or count <= 0:
                raise RuntimeError('invalid_result')
        except KeyboardInterrupt:
            ledger.finish(run_id, 'error', error_code='interrupted')
            raise
        except Exception as error:
            codes = ERROR_CODES | {'scraper_failed', 'empty_collection', 'invalid_result'}
            code = str(error) if str(error) in codes else 'scraper_failed'
            ledger.finish(run_id, 'error', error_code=code)
            raise
        ledger.finish(run_id, 'success', products=count)
        return count
    finally:
        try:
            if acquired:
                ledger.release(owner)
        finally:
            conn.close()


def write_report(report):
    destination = os.environ.get('COLETA_RELATORIO_PATH')
    if destination:
        Path(destination).write_text(json.dumps({'execucoes': report}, ensure_ascii=False), encoding='utf-8')


def main():
    from dotenv import load_dotenv
    load_dotenv(API_DIR / '.env')
    try:
        targets = load_targets(os.environ.get('COLETA_URLS_JSON'))
        if not os.environ.get('DATABASE_URL') or not os.environ.get('OPENAI_API_KEY'):
            raise ValueError('Configure DATABASE_URL e OPENAI_API_KEY no ambiente do agendador.')
    except (ValueError, TypeError):
        print('Configuração inválida: confira COLETA_URLS_JSON, os perfis de lojas e os segredos do agendador.', file=sys.stderr)
        return 2
    import db
    try:
        conn = db.get_connection()
    except Exception:
        print('Falha ao conectar ao banco da coleta; confira configuração e disponibilidade.', file=sys.stderr)
        return 2
    conn.autocommit = True
    acquired = False
    owner = str(uuid.uuid4())
    ledger = RunLedger(conn)
    report = []
    try:
        acquired = ledger.acquire(owner)
        if not acquired:
            print('Já existe uma coleta agendada em execução; nenhuma nova coleta iniciada.')
            return 0
        return run_targets(targets, collect_source, ledger, report=report)
    except Exception:
        print('Falha ao registrar ou executar a coleta. Confira a migração da etapa 15 e a conexão com o banco.', file=sys.stderr)
        return 1
    finally:
        try:
            if acquired:
                ledger.release(owner)
        finally:
            conn.close()
            write_report(report)


if __name__ == '__main__':
    sys.exit(main())
