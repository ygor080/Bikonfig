import io
import json
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from test_manufacturer import functions
from classificacao import CategorizationError, provider_error, input_fingerprint, assessment, parse_classification
from product_context import prepare_product_context
from spec_evidence import validate_categorization
from relatorio_coleta import RunReport

ITEM={'name':'Pneu aro 29','product_url':'https://loja.test/products/pneu?variant=10', 'price':50,
      'image_url':None,'raw_price_text':'50','external_variant_id':'10','description':'Aro 29'}
RESULT={'categoria':'pneus','produto_principal':'Pneu','specs':{'aro':'29'},'evidencias':{'aro':'aro 29'},'opcional':False,'confianca':.95}


class FinalScraperTests(unittest.TestCase):
    def pipeline(self, classify, cached=None, schema_error=False):
        saved, closed, raw = [], [], []
        conn=types.SimpleNamespace(close=lambda:closed.append(True))
        def ensure(*a):
            if schema_error: raise RuntimeError('schema_043_required')
        scope=functions('scraper.py',['scrape_and_store'],{
            'urlparse':urlparse,'get_profile':lambda *a:{'platform':'shopify','display_name':'Loja'},'robots_allows':lambda *a:True,
            'db':types.SimpleNamespace(get_connection=lambda:conn,ensure_scraper_schema=ensure,
                get_or_create_source=lambda *a:1,reconcile_product_urls=lambda *a:set(),
                get_cached_assessment=lambda *a:cached,save_raw_scrape=lambda *a,**k:raw.append(k),
                upsert_product=lambda *a,**k:saved.append(k)),
            'collect_products_shopify':lambda *a:[dict(ITEM)],'categorize_product':classify})
        return scope['scrape_and_store'], saved, closed, raw

    def test_api_auth_failure_never_overwrites_product_or_calls_generic_category(self):
        def classify(*a,**k):raise CategorizationError('ai_auth',True)
        run,saved,closed,raw=self.pipeline(classify)
        with self.assertRaisesRegex(RuntimeError,'ai_auth'):run('https://loja.test/collections/pecas')
        self.assertEqual(saved,[])
        self.assertTrue(closed)
        self.assertEqual(len(raw),1)

    def test_temporary_classification_failure_is_partial_not_success(self):
        def classify(*a,**k):raise CategorizationError('ai_timeout')
        run,saved,closed,_=self.pipeline(classify)
        with self.assertRaisesRegex(RuntimeError,'classification_partial'):run('https://loja.test/collections/pecas')
        self.assertEqual(saved,[])
        self.assertTrue(closed)

    def test_unchanged_input_reuses_analysis_and_revalidates_evidence(self):
        cached={'result':RESULT}
        run,saved,closed,_=self.pipeline(lambda *a,**k:self.fail('não cobrar nova análise'),cached)
        self.assertEqual(run('https://loja.test/collections/pecas'),1)
        self.assertEqual(saved[0]['specs'],{'aro':'29'})
        self.assertIn('fingerprint',saved[0]['scrape_assessment'])
        self.assertTrue(closed)

    def test_cached_unsubstantiated_measure_does_not_bypass_validation(self):
        cached={'result':{**RESULT,'specs':{'aro':'26'},'evidencias':{'aro':'aro 26'}}}
        run,saved,_,_=self.pipeline(lambda *a,**k:self.fail(),cached)
        run('https://loja.test/collections/pecas')
        self.assertEqual(saved[0]['specs'],{})
        self.assertTrue(saved[0]['needs_review'])
        self.assertIn('evidence_not_in_source',saved[0]['scrape_assessment']['review_reasons'])

    def test_missing_migration_stops_before_source_or_product_writes_and_closes_connection(self):
        run,saved,closed,raw=self.pipeline(lambda *a,**k:self.fail(),schema_error=True)
        with self.assertRaisesRegex(RuntimeError,'schema_043_required'):run('https://loja.test/collections/pecas')
        self.assertEqual(saved+raw,[])
        self.assertTrue(closed)

    def test_force_reanalysis_ignores_cache(self):
        calls=[]
        def classify(*a,**k):calls.append(1);return RESULT
        run,saved,_,_=self.pipeline(classify,{'result':RESULT})
        run('https://loja.test/collections/pecas',reanalyze=True)
        self.assertEqual(calls,[1])

    def test_fingerprint_changes_for_content_variant_or_model_not_price(self):
        key=input_fingerprint(ITEM,'modelo')
        self.assertEqual(input_fingerprint({**ITEM,'price':75},'modelo'),key)
        for changed in [{**ITEM,'description':'Aro 26'},{**ITEM,'variant_options':{'Aro':'26'}}]:
            self.assertNotEqual(input_fingerprint(changed,'modelo'),key)
        self.assertNotEqual(input_fingerprint(ITEM,'outro-modelo'),key)

    def test_provider_codes_do_not_contain_raw_secrets(self):
        for status,expected in [(401,'ai_auth'),(404,'ai_model'),(400,'ai_request'),(429,'ai_unavailable'),(503,'ai_unavailable')]:
            error=Exception('PRIVATE_PASSWORD');error.status_code=status
            self.assertEqual(str(provider_error(error)),expected)
        error=Exception();error.code='insufficient_quota'
        self.assertEqual(str(provider_error(error)),'ai_quota')

    def test_duplicate_specs_in_structured_response_are_not_silently_overwritten(self):
        with self.assertRaises(ValueError):parse_classification(json.dumps({'specs':[{'chave':'aro','valor':26,'evidencia':'26'},{'chave':'aro','valor':29,'evidencia':'29'}]}))

    def test_review_explains_variant_conflict_and_omits_unconfirmed_measure(self):
        context=prepare_product_context('Aro 26 ou 29',{}, {'Aro':'29'})
        result=validate_categorization({**RESULT,'specs':{'aro':'26'},'evidencias':{'aro':'Aro 26'}},'Pneu',context,['pneus'])
        self.assertIn('variant_conflict',result['review_reasons'])
        self.assertEqual(result['specs'],{})

    def test_report_is_readable_after_interruption_and_contains_counts(self):
        with tempfile.TemporaryDirectory() as folder,redirect_stdout(io.StringIO()):
            report=RunReport('loja.test','arquivo');report.path=Path(folder)/'report.json'
            report.item('Pneu','review',['low_confidence'])
            report.item('Outra peça','error',['ai_timeout'])
            report.finish('interrupted')
            data=json.loads(report.path.read_text())
            self.assertEqual((data['saved'],data['review'],data['failures']),(1,1,1))
            self.assertEqual(data['status'],'interrupted')
            self.assertFalse(report.path.with_suffix('.tmp').exists())
