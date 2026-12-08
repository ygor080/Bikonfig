"""Ensaio opt-in em cluster PostgreSQL próprio, sem banco real, loja ou IA."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import uuid
from datetime import datetime, timedelta, timezone


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirmar-teste-local',action='store_true',required=True)
    parser.parse_args()
    import psycopg
    from psycopg.rows import dict_row
    import db
    from classificacao import input_fingerprint, assessment
    from spec_evidence import validate_categorization
    from product_context import prepare_product_context
    root=Path(__file__).resolve().parents[1]
    work=root/'.cache'/'scraper-selftest'/uuid.uuid4().hex
    work.mkdir(parents=True)
    pgdata=work/'pgdata'
    bindir=Path(os.environ.get('PG_BIN_DIR',r'C:\Program Files\PostgreSQL\18\bin'))
    def tool(name):return str(bindir/(name+'.exe')) if os.name=='nt' else name
    def run(args):
        result=subprocess.run(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=90,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode:raise RuntimeError('Ferramenta PostgreSQL local falhou. Confira a instalação e os arquivos em .cache/scraper-selftest.')
    try:
        run([tool('initdb'),'-D',str(pgdata),'-U','postgres','--auth=trust','--encoding=UTF8','--no-locale'])
    except Exception:
        print('Não foi possível preparar o banco sintético. Diagnóstico mantido em: ' + str(work))
        raise
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    started=False
    succeeded=False
    try:
        run([tool('pg_ctl'),'-D',str(pgdata),'-l',str(work/'postgres.log'),'-o',f'-h 127.0.0.1 -p {port}','-w','start'])
        started=True
        # DSN construída aqui, exclusivamente loopback. DATABASE_URL não é consultada.
        with psycopg.connect(host='127.0.0.1',port=port,user='postgres',dbname='postgres',sslmode='disable',row_factory=dict_row) as conn:
            try:db.ensure_scraper_schema(conn)
            except RuntimeError as error:assert str(error)=='schema_043_required'
            else:raise AssertionError('Preflight deveria recusar schema ausente')
            sql=(root/'database/schema.sql').read_text(encoding='utf-8').replace('CREATE EXTENSION IF NOT EXISTS pgcrypto;','')
            conn.execute(sql);conn.commit()
            conn.execute((root/'database/migrations/043_auditoria_scraper.sql').read_text(encoding='utf-8'));conn.commit()
            db.ensure_scraper_schema(conn)
            source=db.get_or_create_source(conn,'loja-teste.invalid','Loja sintética')
            at=(datetime.now(timezone.utc)-timedelta(seconds=10)).isoformat()
            item={'name':'Pneu aro 29','description':'Pneu aro 29','price':123.45}
            result=validate_categorization({'categoria':'pneus','produto_principal':'Pneu','specs':{'aro':'29'},'evidencias':{'aro':'aro 29'},'opcional':False,'confianca':.95},item['name'],prepare_product_context(item['description']),['pneus'])
            fp=input_fingerprint(item,'modelo-local')
            audit=assessment(item,result,'modelo-local',fp)
            def save(**changes):
                values=dict(source_id=source,name=item['name'],product_url='https://loja-teste.invalid/products/pneu?variant=10',image_url=None,
                    price=123.45,category_slug='pneus',specs=result['specs'],ai_confidence=.95,needs_review=False,
                    external_variant_id='10',in_stock=True,price_observed_at=at,scrape_assessment=audit)
                values.update(changes)
                return db.upsert_product(conn,**values)
            first=save();second=save()
            assert first==second
            rows=conn.execute('SELECT * FROM products WHERE id=%s',(first,)).fetchone()
            assert rows['scrape_assessment']['fingerprint']==fp
            assert rows['stock_checked_at']==datetime.fromisoformat(at)
            assert conn.execute('SELECT count(*) AS n FROM price_history WHERE product_id=%s',(first,)).fetchone()['n']==1
            assert db.get_cached_assessment(conn,source,'https://loja-teste.invalid/products/pneu?variant=10','10',fp)['result']['specs']=={'aro':'29'}
            assert db.get_cached_assessment(conn,source,'https://loja-teste.invalid/products/pneu?variant=10','10','changed') is None
            conn.execute("UPDATE products SET specs='{}'::jsonb, category_manually_reviewed=true, specs_manually_reviewed=true, manufacturer_manually_reviewed=true, manufacturer='Marca revisada', needs_review=false WHERE id=%s",(first,));conn.commit()
            save(category_slug='outros',specs={'aro':'26'},manufacturer='Marca automática',needs_review=True)
            row=conn.execute('SELECT * FROM products WHERE id=%s',(first,)).fetchone()
            assert row['specs']=={} and row['manufacturer']=='Marca revisada' and not row['needs_review']
            old=(datetime.fromisoformat(at)-timedelta(days=2)).isoformat()
            try:save(price=1,price_observed_at=old)
            except RuntimeError as error:assert str(error)=='stale_source_data';conn.rollback()
            else:raise AssertionError('Arquivo antigo deveria ser recusado')
            assert float(conn.execute('SELECT current_price FROM products WHERE id=%s',(first,)).fetchone()['current_price'])==123.45
            conn.execute("INSERT INTO products (source_id,name,product_url,current_price) VALUES (%s,'Legado','https://loja-teste.invalid/products/legado?utm_source=a',10),(%s,'Legado','https://loja-teste.invalid/products/legado',10)",(source,source));conn.commit()
            assert db.reconcile_product_urls(conn,source)==set()
            legacy=conn.execute("SELECT canonical_url,duplicate_of FROM products WHERE source_id=%s AND name='Legado' ORDER BY product_url",(source,)).fetchall()
            assert all(row['canonical_url']=='https://loja-teste.invalid/products/legado' for row in legacy)
            assert sum(row['duplicate_of'] is not None for row in legacy)==1
            assert db.reconcile_product_urls(conn,source)==set()
            print(json.dumps({'conferencia_em_lote':True,'duplicatas_preservadas':True,'conferencia_idempotente':True}))
            from run_scheduled_scrape import run_manual
            import types
            database=types.SimpleNamespace(ensure_scraper_schema=db.ensure_scraper_schema,
                get_connection=lambda:psycopg.connect(host='127.0.0.1',port=port,user='postgres',dbname='postgres',sslmode='disable',row_factory=dict_row))
            def collect_manual():
                try:run_manual('https://loja-teste.invalid/collections/all',lambda:1,database)
                except RuntimeError as error:assert str(error)=='scrape_busy'
                else:raise AssertionError('Deveria recusar segunda execução')
                return 1
            assert run_manual('https://loja-teste.invalid/collections/all',collect_manual,database)==1
            conn.commit()
            assert conn.execute("SELECT status FROM scrape_runs ORDER BY started_at DESC LIMIT 1").fetchone()['status']=='success'
            assert conn.execute('SELECT count(*) AS n FROM scrape_job_locks').fetchone()['n']==0
            print(json.dumps({'execucao_manual_registrada':True,'concorrencia_recusada':True,'lease_liberado':True}))
            print(json.dumps({'banco_isolado':True,'preflight':True,'migracao_idempotente':True,'auditoria_gravada':True,
                'reimportacao_sem_duplicar':True,'cache_verificado':True,'historico_sem_duplicar':True,
                'revisao_manual_preservada':True,'arquivo_antigo_recusado':True,'data_de_estoque_preservada':True},ensure_ascii=True))
            succeeded=True
    finally:
        try:
            if (pgdata/'postmaster.pid').exists():run([tool('pg_ctl'),'-D',str(pgdata),'-m','fast','-w','stop'])
        except Exception:
            print('Não foi possível encerrar o PostgreSQL de teste. Diagnóstico mantido em: ' + str(work))
            raise
        if succeeded and not (pgdata/'postmaster.pid').exists():
            shutil.rmtree(work)
            print('Ensaio concluído; o banco temporário e os dados sintéticos foram removidos.')
        else:
            print('Ensaio não concluído. Diagnóstico mantido em: ' + str(work))


if __name__=='__main__':main()
