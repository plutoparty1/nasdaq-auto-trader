"""Read-only realized P&L view in the 8765 web app (GET /api/pnl + overview card assets)."""
from __future__ import annotations

import http.client
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from nasdaq_auto_trader import web
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.web import PocketHTTPServer, pnl_view

ASSETS = Path(web.__file__).with_name("web_assets")
SAMPLE = {"rows": [{"kst_date": "2026-12-08", "symbol": "ARCC", "pnl_usd": -0.465, "cost_usd": 19.225,
                    "pnl_krw": -630.4, "cost_krw": 25374.1}],
          "symbols": [], "totals": {"trades": 1, "usd": {"pnl": -0.465, "pct": -2.41}, "krw": {"pnl": -630.4, "pct": -2.48}},
          "meta": {}}


class _Response:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit=-1):
        return self.body if limit < 0 else self.body[:limit]


def _opener(body, status=200, seen=None):
    def open_(request, timeout):
        if seen is not None:
            seen.append((request, timeout))
        return _Response(body if isinstance(body, bytes) else json.dumps(body).encode(), status)
    return open_


def test_passthrough_reads_only_local_sidecar_with_short_timeout():
    seen = []
    status, payload = pnl_view("from=2026-12-01&to=2026-12-09", opener=_opener(SAMPLE, seen=seen))
    assert status == 200 and payload == SAMPLE
    request, timeout = seen[0]
    assert request.get_method() == "GET" and request.data is None
    assert request.full_url == "http://127.0.0.1:8766/api/pnl?from=2026-12-01&to=2026-12-09"
    assert timeout <= 10
    assert not any(k.lower() in ("x-pocket-token", "cookie", "authorization") for k in request.headers)


@pytest.mark.parametrize("opener", [
    lambda r, timeout: (_ for _ in ()).throw(urllib.error.URLError("refused")),
    lambda r, timeout: (_ for _ in ()).throw(TimeoutError()),
    _opener(SAMPLE, status=500),
    _opener(b"not json"),
    _opener(b'{"rows": [], "totals": {"x": NaN}}'),
    _opener({"rows": "x", "totals": {}}),
    _opener({"error": "boom"}),
    _opener(b"{" + b" " * (web.PNL_MAX_BYTES + 5) + b"}"),
])
def test_unavailable_sidecar_degrades_to_message(opener):
    assert pnl_view("", opener=opener) == (503, {"error": "손익 데이터를 불러오지 못했습니다."})


@pytest.mark.parametrize("query", ["from=2026-13-01", "to=yesterday", "from=2026-1-1", "from=2026-12-01T00:00"])
def test_bad_dates_rejected_without_contacting_sidecar(query):
    seen = []
    status, payload = pnl_view(query, opener=_opener(SAMPLE, seen=seen))
    assert status == 400 and not seen


class _FakeSidecar(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).calls.append(("GET", self.path))
        data = json.dumps(SAMPLE).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        type(self).calls.append(("POST", self.path))
        self.send_response(500)
        self.end_headers()


@pytest.fixture
def servers(tmp_path, monkeypatch):
    _FakeSidecar.calls = []
    side = ThreadingHTTPServer(("127.0.0.1", 0), _FakeSidecar)
    threading.Thread(target=side.serve_forever, daemon=True).start()
    monkeypatch.setattr(web, "PNL_UPSTREAM", f"http://127.0.0.1:{side.server_address[1]}/api/pnl")
    app = PocketHTTPServer(("127.0.0.1", 0), LiveWebService(tmp_path))
    threading.Thread(target=app.serve_forever, daemon=True).start()
    yield app
    app.shutdown(); app.server_close(); side.shutdown(); side.server_close()


def _call(app, method, path, body=None, headers=None):
    con = http.client.HTTPConnection("127.0.0.1", app.server_address[1], timeout=5)
    try:
        con.request(method, path, body, headers or {})
        r = con.getresponse()
        return r.status, r.read(), r.getheader("Content-Type")
    finally:
        con.close()


def test_http_endpoint_and_assets(servers):
    status, body, ctype = _call(servers, "GET", "/api/pnl?from=&to=")
    assert status == 200 and json.loads(body) == SAMPLE and ctype.startswith("application/json")
    assert _FakeSidecar.calls == [("GET", "/api/pnl?from=&to=")]
    for path, kind in (("/pnl.js", "text/javascript"), ("/pnl.css", "text/css")):
        status, body, ctype = _call(servers, "GET", path)
        assert status == 200 and ctype.startswith(kind) and body
    assert _call(servers, "GET", "/api/pnl", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403


def test_post_never_reaches_sidecar(servers):
    status, _, _ = _call(servers, "POST", "/api/pnl", b"{}", {"Content-Type": "application/json"})
    assert status >= 400
    assert all(method == "GET" for method, _ in _FakeSidecar.calls) and not _FakeSidecar.calls


def test_overview_and_tab_are_wired_in_assets():
    index = (ASSETS / "index.html").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")
    pnl = (ASSETS / "pnl.js").read_text(encoding="utf-8")
    assert 'href="#pnl" data-page="pnl"' in index
    assert index.index('src="/pnl.js"') < index.index('src="/app.js"')
    assert 'href="/pnl.css"' in index
    assert "pnl:'실현손익'" in app and "pnl:pnlPage" in app
    assert "summary()+pnlOverviewCard()+" in app
    # The 8766 sidecar patches these exact strings; keep them absent so it cannot double-inject.
    assert "dirty=false;}" not in app and '<a href="#settings" data-page="settings">' not in index
    assert "window.__pnlOverview=" in pnl and "if(window.__pnlLoaded)return;" in pnl
    assert "손익 데이터를 불러오지 못했습니다." in pnl and "손익 현황" in pnl
    for word in ("/api/confirm", "/api/start", "/api/off", "method:'POST'", 'method:"POST"', "X-Pocket-Token"):
        assert word not in pnl
