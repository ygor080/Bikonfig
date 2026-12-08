import io
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch
from test_manufacturer import API
from http_coleta import get_response, retry_seconds, ColetaHTTPError
import run_scheduled_scrape as job


def response(status, retry=None, text=''):
    return types.SimpleNamespace(status_code=status, headers={'Retry-After': retry}, text=text, close=lambda: None)


class HttpColetaTests(unittest.TestCase):
    def test_retry_after_accepts_seconds_and_http_date(self):
        self.assertEqual(retry_seconds('12'), 12)
        now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        self.assertEqual(retry_seconds('Wed, 18 Nov 2026 12:01:00 GMT', now), 60)
        for value in ['invalid', 'NaN', 'Infinity', None]:
            self.assertIsNone(retry_seconds(value))

    def test_429_then_success_respects_wait_and_keeps_tls_verification(self):
        calls, waits, events = [], [], []
        results = iter([response(429, '17'), response(200)])
        def get(url, **kwargs):
            calls.append(kwargs)
            return next(results)
        self.assertEqual(get_response('https://loja.test', request_get=get, sleep=waits.append, notify=events.append).status_code, 200)
        self.assertEqual(waits, [17])
        self.assertEqual(len(calls), 2)
        self.assertNotIn('verify', calls[0])
        self.assertIn('bikonfig1@gmail.com', calls[0]['headers']['User-Agent'])

    def test_persistent_429_stops_after_three_requests_and_only_emits_known_marker(self):
        waits, events, calls = [], [], []
        def get(*args, **kwargs):
            calls.append(1)
            return response(429, text='local_rate_limited PRIVATE_SECRET')
        with self.assertRaisesRegex(ColetaHTTPError, 'http_429'):
            get_response('https://loja.test', request_get=get, sleep=waits.append, notify=events.append)
        self.assertEqual(len(calls), 3)
        self.assertEqual(waits, [30, 60])
        self.assertEqual(events[-1]['marker'], 'local_rate_limited')
        self.assertNotIn('PRIVATE_SECRET', str(events))

    def test_long_retry_after_stops_without_retrying_earlier(self):
        waits, events = [], []
        with self.assertRaisesRegex(ColetaHTTPError, 'http_429'):
            get_response('https://loja.test', request_get=lambda *a, **k: response(429, '3600'), sleep=waits.append, notify=events.append)
        self.assertEqual(waits, [])
        self.assertEqual(events[-1]['retry_after'], 3600)

    def test_tls_failure_does_not_log_private_message_or_retry(self):
        class SSLError(Exception): pass
        events=[]
        def get(*a, **k): raise SSLError('PASSWORD_SECRET')
        with self.assertRaisesRegex(ColetaHTTPError, 'tls_error'):
            get_response('https://loja.test', request_get=get, notify=events.append)
        self.assertNotIn('PASSWORD', str(events))

    def test_child_http_error_is_preserved_without_printing_arbitrary_output(self):
        class Child:
            returncode=1
            stdout=io.StringIO('private output\nBIKONFIG_ERROR {"code":"http_429"}\n')
            def __enter__(self): return self
            def __exit__(self,*a): self.stdout.close()
            def wait(self): return 1
            def poll(self): return 1
        with patch.object(job.subprocess,'Popen',return_value=Child()), redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError,'http_429'):
                job.collect_source('https://pedalokos.com.br/collections/componentes', 10)
        self.assertNotIn('private output',output.getvalue())

    def test_forbidden_is_not_retried(self):
        with self.assertRaisesRegex(ColetaHTTPError,'http_403'):
            get_response('https://loja.test',request_get=lambda *a,**k:response(403),sleep=lambda n:self.fail('não deve repetir'),notify=lambda e:None)
