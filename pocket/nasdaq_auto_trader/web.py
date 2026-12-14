"""한국어 웹앱. python -m nasdaq_auto_trader.web --open"""
from __future__ import annotations

import argparse
import os
import hashlib
from datetime import UTC,datetime
import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from datetime import date
import urllib.request

from .pocket_live import LiveWebService

ASSETS = Path(__file__).with_name("web_assets")
# Realized P&L is read from the local read-only P&L sidecar. This server never
# writes the ledger and never forwards tokens, cookies or broker credentials.
PNL_UPSTREAM = "http://127.0.0.1:8766/api/pnl"
PNL_UNAVAILABLE = "손익 데이터를 불러오지 못했습니다."
PNL_MAX_BYTES = 5_000_000


def _reject_constant(value):
    raise ValueError("non-finite number")


def pnl_view(query, opener=None, timeout=10):
    """Return (status, payload) for GET /api/pnl. Read-only; failures degrade to 503."""
    params = parse_qs(query or "")
    values = {}
    for key in ("from", "to"):
        value = (params.get(key) or [""])[0]
        if value:
            try:
                if len(value) != 10:
                    raise ValueError(value)
                date.fromisoformat(value)
            except ValueError:
                return 400, {"error": "날짜 형식을 확인해 주세요 (YYYY-MM-DD)."}
        values[key] = value
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        request = urllib.request.Request(PNL_UPSTREAM + "?" + urlencode(values), method="GET",
                                         headers={"Accept": "application/json"})
        with opener(request, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                raise ValueError("upstream status")
            body = response.read(PNL_MAX_BYTES + 1)
        if len(body) > PNL_MAX_BYTES:
            raise ValueError("upstream too large")
        payload = json.loads(body, parse_constant=_reject_constant)
        if not (isinstance(payload, dict) and isinstance(payload.get("totals"), dict)
                and isinstance(payload.get("rows"), list)):
            raise ValueError("upstream shape")
        return 200, payload
    except Exception:  # noqa: BLE001 - any sidecar problem is shown as unavailable
        return 503, {"error": PNL_UNAVAILABLE}


class PocketHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service, observation_root=None):
        self.service = service
        self.observation_root = observation_root
        self.worker = None
        self.started_at = datetime.now(UTC).isoformat()
        self.source_digest = hashlib.sha256(b"".join(p.name.encode()+p.read_bytes() for p in sorted(Path(__file__).parent.rglob("*.py")))).hexdigest()
        self.token = secrets.token_urlsafe(32)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "NasdaqPocket/1"

    def log_message(self, *args):
        pass  # Never log request bodies, credentials, tokens or broker payloads.

    def _allowed(self):
        host = self.headers.get("Host", "")
        port = self.server.server_address[1]
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        if self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin == "http://" + host

    def _send(self, status, payload, content_type="application/json; charset=utf-8", *, policy=None):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode() if isinstance(payload, (dict, list)) else payload
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", policy or "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._allowed():
            self._send(403, {"error": "이 컴퓨터의 웹앱 주소에서 접속해 주세요."})
            return
        path = urlsplit(self.path).path
        if path == "/api/health":
            from .production_runtime import BUILD_ID
            health=self.server.service.health.snapshot()
            heartbeat=health.get('worker_heartbeat')
            age=(datetime.now(UTC)-datetime.fromisoformat(heartbeat)).total_seconds() if heartbeat else 1e9
            live=bool(self.server.worker and self.server.worker.is_alive() and age<300)
            self._send(200,{'service':'NasdaqPocket','build_id':BUILD_ID,'pid':os.getpid(),
                'started_at':self.server.started_at,'source_sha256':self.server.source_digest,
                'worker_alive':live,'heartbeat_age_seconds':age,'health':health})
        elif path in ("/api/observation", "/observation"):
            from . import observation_web
            view, document = observation_web.publication(self.server.observation_root,
                getattr(self.server.service, "account_id", ""), datetime.now(UTC))
            if path == "/api/observation":
                self._send(200, view)
            else:
                http_status = 200 if document else (404 if view["status"] == "missing" else 503)
                self._send(http_status, observation_web.page(view, document), "text/html; charset=utf-8",
                           policy=observation_web.SANDBOX)
        elif path == "/api/report":
            jobs=self.server.service.research
            report=jobs.root/'latest-daily.html' if jobs else None
            self._send(200 if report and report.is_file() else 404,
                report.read_bytes() if report and report.is_file() else '보고서 수집을 기다립니다.',
                'text/html; charset=utf-8')
        elif path == "/runtime.js":
            self._send(200, "window.POCKET_RUNTIME=" + json.dumps({"local": True, "token": self.server.token}) + ";", "text/javascript; charset=utf-8")
        elif path == "/api/state":
            self._send(200, self.server.service.status())
        elif path == "/api/strategy-modes":
            self._send(200, self.server.service.strategy_modes())
        elif path == "/api/live":
            self._send(200, self.server.service.status())
        elif path == "/api/export":
            self._send(200, self.server.service.export_csv(), "text/csv; charset=utf-8")
        elif path == "/api/pnl":
            status, payload = pnl_view(urlsplit(self.path).query)
            self._send(status, payload)
        else:
            # An exact asset allowlist cannot expose database/config files or traversal paths.
            names = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js",
                     "/styles.css": "styles.css", "/icon.svg": "icon.svg",
                     "/pnl.js": "pnl.js", "/pnl.css": "pnl.css"}
            filename = names.get(path)
            if filename is None or not (ASSETS / filename).is_file():
                self._send(404, {"error": "페이지를 찾을 수 없습니다."})
                return
            content_type = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml"}[Path(filename).suffix]
            self._send(200, (ASSETS / filename).read_bytes(), content_type + "; charset=utf-8")

    def _discard_denied_body(self):
        # On Windows, closing with unread request bytes can reset the stream
        # before the client receives its 403. Bound both bytes and read time;
        # untrusted JSON is never parsed or dispatched on this path.
        previous_timeout=self.connection.gettimeout()
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<=length<=1_000_000:
                self.close_connection=True
                return
            deadline=time.monotonic()+1.0
            while length:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    self.close_connection=True
                    break
                self.connection.settimeout(remaining)
                chunk=self.rfile.read1(min(length,65536))
                if not chunk:break
                length-=len(chunk)
        except (ValueError,OSError):
            self.close_connection=True
        finally:
            self.connection.settimeout(previous_timeout)

    def do_POST(self):
        token = self.headers.get("X-Pocket-Token", "")
        if not self._allowed() or not secrets.compare_digest(token, self.server.token):
            self._discard_denied_body()
            self._send(403, {"error": "보안 확인이 만료됐습니다. 화면을 새로고침해 주세요."})
            return
        try:
            self.connection.settimeout(10)
            length = int(self.headers.get("Content-Length", "0"))
            max_length=512000 if urlsplit(self.path).path=='/api/cashflows' else 16384
            if not 0 < length <= max_length or self.headers.get_content_type() != "application/json":
                # Consume bounded rejected bodies so Windows does not reset the
                # socket and discard the JSON error while unread bytes remain.
                if 0 < length <= 1_000_000:
                    remaining=length
                    while remaining:
                        chunk=self.rfile.read(min(remaining,65536))
                        if not chunk:break
                        remaining-=len(chunk)
                raise ValueError("요청 형식 또는 크기가 올바르지 않습니다.")
            value = json.loads(self.rfile.read(length), parse_constant=lambda _: (_ for _ in ()).throw(ValueError("숫자를 확인해 주세요.")))
            if not isinstance(value, dict):
                raise ValueError("입력 형식을 확인해 주세요.")
            service = self.server.service
            path = urlsplit(self.path).path
            if path == "/api/server/restart":
                # Stop submissions before server shutdown; saved consent remains
                # bound and pending/unknown orders remain durable for restart.
                service.stop_requested.set()
                if service.service:service.service.gate.set_submission_enabled(False)
                threading.Thread(target=self.server.shutdown,daemon=True).start()
                self._send(200,{'status':'stopping','orders_submitted':False})
                return
            elif path == "/api/settings":
                result = service.configure(value)
            elif path == "/api/strategy-modes":
                result = service.configure_strategy_modes(value)
            elif path == "/api/scan":
                result = service.refresh()
            elif path == "/api/start":
                result = service.prepare_on()
            elif path == "/api/confirm":
                result = service.turn_on(value.get("review_digest"), value.get("accepted"))
            elif path == "/api/off":
                result = service.turn_off()
            elif path == "/api/fees":
                result = service.configure_fees(value)
            elif path == "/api/cashflows":
                result = service.import_cashflows(value)
            else:
                self._send(404, {"error": "이 기능은 연결되지 않았습니다."})
                return
            self._send(200, result)
        except (ValueError, TypeError, KeyError) as error:
            self._send(400, {"error": str(error) if isinstance(error, ValueError) else "입력값을 확인해 주세요."})
        except Exception:
            self._send(500, {"error": "처리를 완료하지 못했습니다. 거래 상태를 다시 확인해 주세요."})


def main(argv=None):
    parser = argparse.ArgumentParser(description="나스닥 포켓 한국어 웹앱")
    parser.add_argument("--port", type=int, default=8765, help="웹앱 포트 (기본 8765)")
    parser.add_argument("--state-dir", type=Path, default=Path(".pocket-state"))
    parser.add_argument("--production-dir", type=Path, help="명시적으로 연결할 기존 정식 운영 폴더")
    parser.add_argument("--original-data", type=Path, help="기존 증권사 연결 자료 폴더")
    parser.add_argument("--open", action="store_true", help="브라우저 열기")
    args = parser.parse_args(argv)
    if bool(args.production_dir) != bool(args.original_data):
        parser.error("--production-dir과 --original-data를 함께 지정해야 합니다.")
    if not 1024 <= args.port <= 65535:
        parser.error("포트는 1024~65535 사이여야 합니다.")
    service = LiveWebService(args.state_dir.resolve(), args.production_dir.resolve() if args.production_dir else None,
                             args.original_data.resolve() if args.original_data else None)
    study_root = args.production_dir.resolve().parent / "entry-shadow-v1" if args.production_dir else None
    server = PocketHTTPServer(("127.0.0.1", args.port), service, observation_root=study_root)
    stop = threading.Event()

    def worker():
        next_scan = time.monotonic() + 60
        initial_scan = True
        while not stop.wait(1):
            service.health.mark('worker','running')
            try:
                if initial_scan:
                    service.refresh()
                    initial_scan = False
                    next_scan = time.monotonic() + 60
                service.tick()
                if service.research:service.research.tick()
                if time.monotonic() >= next_scan:
                    service.refresh()
                    next_scan = time.monotonic() + 60
            except Exception as exc:
                service.health.error('worker',exc)
                if service.service:
                    service.service.gate.set_submission_enabled(False)
                # Keep the health endpoint and diagnostic UI alive. No new
                # submissions until the ordinary lifecycle checks succeed.
                next_scan=time.monotonic()+60
        service.health.mark('worker','stopped')

    server.worker=threading.Thread(target=worker, name='nasdaq-operator', daemon=True)
    server.worker.start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"나스닥 포켓: {url}\n실거래 전용 · 시작 상태: 꺼짐 · 종료: Ctrl+C", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        # Closing the server preserves the user's bounded recurring consent.
        # Only the explicit OFF action revokes future automatic starts.
        if service.service:
            service.service.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
