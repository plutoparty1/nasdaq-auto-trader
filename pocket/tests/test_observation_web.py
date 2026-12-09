from datetime import UTC, datetime, timedelta
import hashlib
import http.client
import json
import threading
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import observation_web as view
from nasdaq_auto_trader.web import PocketHTTPServer


NOW = datetime(2026, 11, 23, 16, tzinfo=UTC)
ACCOUNT = "a" * 64
REPORT = '<html><head><title>보고서</title></head><body><main><h1>합성 관찰</h1><p>모의 신호 3건</p></main></body></html>'


def publish(root, *, mode="observing", checked=NOW, next_open=None, content=REPORT, **changes):
    (root/"status.json").write_text("{}", encoding="utf-8")
    (root/"report.html").write_bytes(content.encode())
    stat = (root/"status.json").stat()
    index = {"schema": 1, "mode": mode, "account_digest": ACCOUNT, "build_id": view.BUILD_ID,
             "checked_at": checked.isoformat(), "next_open_at": next_open, "status_revision": [stat.st_size, stat.st_mtime_ns],
             "report_sha256": hashlib.sha256(content.encode()).hexdigest(), **changes}
    (root/"web-view.json").write_text(json.dumps(index), encoding="utf-8")


@pytest.mark.parametrize("minutes,expected", [(1, "fresh"), (3, "fresh"), (4, "stale"), (-1, "invalid")])
def test_age_is_based_on_real_clock_instead_of_last_stored_mode(tmp_path, minutes, expected):
    publish(tmp_path)
    result, body = view.publication(tmp_path, ACCOUNT, NOW+timedelta(minutes=minutes))
    assert result["status"] == expected
    assert result["report_available"] == bool(body) == (expected != "invalid")
    if expected == "stale":
        assert "이후 관찰은 확인되지 않았습니다" in view.page(result, body)


def test_waiting_past_open_is_stale_even_before_heartbeat_timeout(tmp_path):
    publish(tmp_path, mode="waiting_open", next_open=(NOW+timedelta(seconds=30)).isoformat())
    result, _ = view.publication(tmp_path, ACCOUNT, NOW+timedelta(seconds=31))
    assert result["status"] == "stale" and result["next_open_at"] is None


@pytest.mark.parametrize("patch", [{"account_digest":"b"*64}, {"build_id":"old-release"},
                                  {"mode":"unknown"}, {"checked_at":"2026-11-23"}, {"schema":True},
                                  {"report_sha256":"0"*64}, {"status_revision":[1,1]}])
def test_incomplete_or_different_scope_returns_no_document(tmp_path, patch):
    publish(tmp_path, **patch)
    public, doc = view.publication(tmp_path, ACCOUNT, NOW)
    assert not public["report_available"] and doc is None
    assert set(public) == {"status", "mode", "report_available", "checked_at", "next_open_at"}
    assert public["checked_at"] is None


def test_partial_oversized_and_changed_document_do_not_replace_previous_revision(tmp_path, monkeypatch):
    assert view.publication(tmp_path, ACCOUNT, NOW)[0]["status"] == "missing"
    publish(tmp_path)
    (tmp_path/"status.json").write_text('{"mode":"blocked"}', encoding="utf-8")
    assert view.publication(tmp_path, ACCOUNT, NOW)[0]["status"] == "invalid"
    publish(tmp_path)
    monkeypatch.setattr(view, "REPORT_LIMIT", 16)
    assert view.publication(tmp_path, ACCOUNT, NOW)[0]["status"] == "invalid"
    (tmp_path/"web-view.json").write_bytes(b"{")
    assert view.publication(tmp_path, ACCOUNT, NOW)[0]["status"] == "invalid"


def test_fixture_server_serves_only_passive_report_and_always_no_store(tmp_path):
    doc = REPORT.replace("<main>", '<main><a href="/runtime.js">돌아가기</a><script>private fixture text</script><form></form>')
    publish(tmp_path, checked=datetime.now(UTC), mode="blocked", content=doc)
    server = PocketHTTPServer(("127.0.0.1", 0), SimpleNamespace(account_id=ACCOUNT), observation_root=tmp_path)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.request("GET", "/observation")
        response = conn.getresponse()
        assert response.status == 200 and response.getheader("Cache-Control") == "no-store"
        assert response.getheader("Content-Security-Policy") == view.SANDBOX
        served = response.read().decode()
        assert "합성 관찰" in served and "관찰 자료 점검 필요" in served
        assert "/runtime.js" not in served and "private fixture text" not in served and "<form" not in served
        conn.request("GET", "/api/observation")
        result = json.load(conn.getresponse())
        assert result["status"] == "blocked" and result["report_available"]
        conn.request("GET", "/api/observation", headers={"Host":"outside.invalid"})
        denied = conn.getresponse()
        assert denied.status == 403
        denied.read()
        conn.request("GET", "/observation", headers={"Sec-Fetch-Site":"cross-site"})
        denied = conn.getresponse()
        assert denied.status == 403
        denied.read()
        (tmp_path/"report.html").write_text("replaced", encoding="utf-8")
        conn.request("GET", "/observation")
        denied = conn.getresponse()
        assert denied.status == 503 and "합성 관찰" not in denied.read().decode()
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join()
