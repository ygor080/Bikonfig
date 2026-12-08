"""Relatório local incremental, sem credenciais nem mensagens brutas de erro."""
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path


class RunReport:
    def __init__(self, source, mode):
        self.path = Path(__file__).resolve().parents[1] / '.cache' / 'coletas' / (uuid.uuid4().hex + '.json')
        self.data = {'source':source,'mode':mode,'started_at':datetime.now(timezone.utc).isoformat(),
                     'status':'running','saved':0,'review':0,'cached':0,'failures':0,'items':[]}

    def item(self, name, status, reasons=None, cached=False):
        self.data['items'].append({'name':name[:200],'status':status,'reasons':reasons or [],'cached':cached})
        self.data['failures' if status=='error' else 'saved'] += 1
        self.data['review'] += int(status=='review')
        self.data['cached'] += int(cached)
        self.write()

    def write(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(self.data,ensure_ascii=True,allow_nan=False,indent=2),encoding='utf-8')
            os.replace(temp,self.path)
        finally:
            temp.unlink(missing_ok=True)

    def finish(self, status):
        self.data.update(status=status,finished_at=datetime.now(timezone.utc).isoformat())
        self.write()
        print('Relatório local: ' + str(self.path),flush=True)
        print('BIKONFIG_PROGRESS ' + json.dumps({'event':'summary', **{k:self.data[k] for k in ('saved','review','failures','cached')}}),flush=True)
