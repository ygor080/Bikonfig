"""Contrato de classificação, identificação de falhas e auditoria de entrada."""
import hashlib
import json
from product_context import prepare_product_context

ANALYSIS_VERSION = '2026-11-18-v1'
AI_ERROR_CODES = {'ai_auth', 'ai_quota', 'ai_model', 'ai_request', 'ai_timeout', 'ai_unavailable', 'ai_response'}


class CategorizationError(RuntimeError):
    def __init__(self, code, fatal=False):
        self.code = code
        self.fatal = fatal
        super().__init__(code)


def provider_error(error):
    status = getattr(error, 'status_code', None)
    code = getattr(error, 'code', None)
    if status in (401, 403): return CategorizationError('ai_auth', True)
    if status == 404: return CategorizationError('ai_model', True)
    if code == 'insufficient_quota': return CategorizationError('ai_quota', True)
    if status == 400: return CategorizationError('ai_request', True)
    if status == 429 or isinstance(status, int) and status >= 500: return CategorizationError('ai_unavailable')
    if 'timeout' in type(error).__name__.lower(): return CategorizationError('ai_timeout')
    return CategorizationError('ai_response')


def response_format(categories):
    scalar = {'anyOf': [{'type':'string'}, {'type':'number'}, {'type':'boolean'}]}
    schema = {'type':'object','additionalProperties':False,'required':['produto_principal','categoria','specs','opcional','confianca'],
        'properties':{'produto_principal':{'type':'string'}, 'categoria':{'type':'string','enum':categories},
        'specs':{'type':'array','items':{'type':'object','additionalProperties':False,'required':['chave','valor','evidencia'],
            'properties':{'chave':{'type':'string'},'valor':scalar,'evidencia':{'type':'string'}}}},
        'opcional':{'type':'boolean'},'confianca':{'type':'number'}}}
    return {'type':'json_schema','json_schema':{'name':'componente_bicicleta','strict':True,'schema':schema}}


def parse_classification(raw):
    result = json.loads(raw)
    if not isinstance(result, dict): raise ValueError('invalid result')
    if not isinstance(result.get('specs'), list): raise ValueError('invalid specs')
    specs, evidence = {}, {}
    for item in result['specs']:
        key = item['chave']
        if key in specs: raise ValueError('duplicate spec')
        specs[key], evidence[key] = item['valor'], item['evidencia']
    return {**result, 'specs': specs, 'evidencias': evidence}


def input_fingerprint(item, model):
    context = prepare_product_context(item.get('description',''),item.get('technical_attributes'),item.get('variant_options'))
    payload = {'version':ANALYSIS_VERSION,'model':model,'name':item['name'],'context':context}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=True,allow_nan=False).encode()).hexdigest()


def assessment(item, result, model, fingerprint, identity_conflict=False):
    reasons = set(result.get('review_reasons', []))
    if result['confianca'] < .7: reasons.add('low_confidence')
    if item.get('context_incomplete'): reasons.add('incomplete_context')
    if identity_conflict: reasons.add('identity_conflict')
    import math
    price = item.get('price')
    if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0:
        reasons.add('invalid_price')
    return {'version':ANALYSIS_VERSION,'model':model,'fingerprint':fingerprint,
            'review_reasons':sorted(reasons),'result':result}
