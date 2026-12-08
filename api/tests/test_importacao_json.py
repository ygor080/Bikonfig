import json
import tempfile
import types
import unittest
from pathlib import Path
from urllib.parse import urlparse
from test_manufacturer import functions
from importacao_json import load_saved_pages


class ImportacaoJsonTests(unittest.TestCase):
    def test_two_saved_pages_are_parsed_without_network_and_keep_variant_positions(self):
        pages=[]
        with tempfile.TemporaryDirectory() as folder:
            for index in [1,2]:
                file=Path(folder)/f'pedalokos-pagina{index+1}.json'
                file.write_text(json.dumps({'products':[{'id':index,'title':f'Peça {index}', 'handle':f'peca-{index}-6º',
                    'variants':[{'id':index*10,'title':'Default Title','price':'12.50','available':True}]}]}),encoding='utf-8')
                pages.append(str(file))
            saved=load_saved_pages(pages)
        scope=functions('scraper.py',['collect_products_shopify','parse_shopify_price'],{
            'urlparse':urlparse,'re':__import__('re'),'SHOPIFY_PAGE_SIZE':250,
            'requests':types.SimpleNamespace(get=lambda *a,**k:self.fail('não consultar a loja')),
            'time':types.SimpleNamespace(sleep=lambda *a:self.fail('não aguardar rede'))})
        import io
        from contextlib import redirect_stdout
        output=io.StringIO()
        with redirect_stdout(output):
            products=scope['collect_products_shopify']('https://pedalokos.com.br/collections/componentes',saved_pages=saved)
        self.assertIn('Arquivo 2/2: pedalokos-pagina3.json',output.getvalue())
        self.assertEqual(len(products),2)
        self.assertEqual(products[0]['price'],12.5)
        self.assertIn('peca-1-6', products[0]['product_url'])
        self.assertTrue(products[0]['in_stock'])
        self.assertEqual(products[0]['external_variant_id'],'10')
        self.assertIn('variant=10',products[0]['product_url'])
        self.assertEqual(products[0]['price_observed_at'],saved[0]['observed_at'])

    def test_html_and_malformed_products_are_rejected(self):
        for payload in ['<html>não é JSON</html>', '{}', '{"products":[null]}',
                        '{"products":[{"title":"Peça","handle":"../other","variants":[]}]}']:
            with self.subTest(payload=payload),tempfile.TemporaryDirectory() as folder:
                file=Path(folder)/'page.json';file.write_text(payload,encoding='utf-8')
                with self.assertRaises(ValueError):load_saved_pages([str(file)])

    def test_invalid_file_does_not_open_database(self):
        scope=functions('scraper.py',['scrape_and_store'],{'urlparse':urlparse,
            'get_profile':lambda *a:{'platform':'shopify'},'robots_allows':lambda *a:True,
            'load_saved_pages':load_saved_pages,
            'db':types.SimpleNamespace(get_connection=lambda:self.fail('não abrir banco'))})
        with self.assertRaises(ValueError):scope['scrape_and_store']('https://pedalokos.com.br/collections/componentes',json_files=[])
