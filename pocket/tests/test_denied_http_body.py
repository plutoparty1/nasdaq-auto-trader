from io import BytesIO
from types import SimpleNamespace
import pytest
from nasdaq_auto_trader.web import Handler

@pytest.mark.parametrize('origin_allowed',[True,False])
@pytest.mark.parametrize('body',[b'{}',b'not JSON: '+b'x'*20000])
def test_denied_requests_consume_body_before_403_without_dispatch(origin_allowed,body):
    h=object.__new__(Handler)
    h.headers={'Content-Length':str(len(body)),'X-Pocket-Token':'invalid'}
    h._allowed=lambda:origin_allowed
    h.server=SimpleNamespace(token='valid')
    h.rfile=BytesIO(body);timeouts=[]
    h.connection=SimpleNamespace(gettimeout=lambda:None,settimeout=timeouts.append)
    sent=[]
    h._send=lambda status,payload:sent.append((status,h.rfile.tell()))
    h.do_POST()
    assert sent==[(403,len(body))] and 0<timeouts[0]<=1.0 and timeouts[-1] is None

def test_denied_oversized_request_cannot_force_unbounded_read():
    h=object.__new__(Handler);h.headers={'Content-Length':'2000000'}
    h.rfile=BytesIO(b'not consumed')
    h.connection=SimpleNamespace(gettimeout=lambda:None,settimeout=lambda value:None)
    h._discard_denied_body()
    assert h.close_connection and h.rfile.tell()==0

def test_denied_slow_upload_has_total_time_bound(monkeypatch):
    clock=iter([0,0,2])
    monkeypatch.setattr('nasdaq_auto_trader.web.time.monotonic',lambda:next(clock))
    h=object.__new__(Handler);h.headers={'Content-Length':'100'}
    reads=[]
    h.rfile=SimpleNamespace(read1=lambda n:reads.append(n) or b'x')
    h.connection=SimpleNamespace(gettimeout=lambda:None,settimeout=lambda value:None)
    h._discard_denied_body()
    assert h.close_connection and len(reads)==1
