"""Credential-free durable operational diagnostics and worker heartbeat."""
from __future__ import annotations
import json
import threading
import traceback
from datetime import UTC, datetime
from pathlib import Path

class HealthLog:
    def __init__(self,path:Path):
        self.path=path;self.lock=threading.RLock()
        self.state={'worker':'starting','started_at':datetime.now(UTC).isoformat(),
                    'heartbeat':'','worker_heartbeat':'','last_error':None,'jobs':{}}
    def mark(self,phase,state='completed',details=None):
        now=datetime.now(UTC).isoformat()
        with self.lock:
            self.state['heartbeat']=now
            if phase=='worker':
                self.state['worker']=state
                self.state['worker_heartbeat']=now
            else:self.state['jobs'][phase]={'at':now,'status':state,**(details or {})}
    def error(self,phase,exc):
        # Frame names/lines and exception types are useful without persisting
        # raw broker responses, exception arguments or credentials.
        event={'at':datetime.now(UTC).isoformat(),'phase':phase,'type':type(exc).__name__,
               'frames':[{'file':Path(f.filename).name,'line':f.lineno,'function':f.name}
                         for f in traceback.extract_tb(exc.__traceback__)]}
        diagnostics=getattr(exc,'diagnostics',None)
        if isinstance(diagnostics,dict) and diagnostics:
            from .brokers.kis_diagnostics import public_diagnostics
            safe=public_diagnostics(diagnostics)
            if safe:
                event['broker']=safe
        with self.lock:
            self.state['last_error']=event
            self.mark(phase,'retry_wait',{'error_type':type(exc).__name__})
            self.path.parent.mkdir(parents=True,exist_ok=True)
            if self.path.exists() and self.path.stat().st_size>2_000_000:
                self.path.replace(self.path.with_suffix('.previous.jsonl'))
            with self.path.open('a',encoding='utf-8') as stream:stream.write(json.dumps(event)+'\n')
    def snapshot(self):
        with self.lock:return json.loads(json.dumps(self.state))
