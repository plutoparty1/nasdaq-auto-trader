from __future__ import annotations

import http.client
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nasdaq_auto_trader.performance_insights import SCHEMA, InsightError, resolve_under
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.web import PocketHTTPServer


def ledger(trades, checked_at=None):
    return {
        "schema": SCHEMA,
        "checked_at": checked_at or datetime.now(UTC).isoformat(),
        "trades": trades,
    }


def one_trade():
    return {
        "symbol": "WEN",
        "exit_date": "2026-12-02",
        "qty": 1,
        "gross_pnl_usd": 1.2,
        "fee_usd": 0.2,
        "net_pnl_usd": 1.0,
        "exit_reasons": ["trailing_profit_protection"],
        "hold_days": 2,
    }


def test_insight_code_does_not_reference_order_paths():
    root = Path(__file__).resolve().parents[1] / "nasdaq_auto_trader"
    text = (root / "performance_insights.py").read_text(encoding="utf-8")
    live = (root / "pocket_live.py").read_text(encoding="utf-8")
    web = (root / "web.py").read_text(encoding="utf-8")
    for banned in ("make_client", "live_canary", "submit_order", "place_order"):
        assert banned not in text
    assert "def performance(" in live
    assert "refresh()" not in live.split("def performance(", 1)[1].split("def _comparison_roots", 1)[0]
    assert 'path == "/api/performance"' in web
    assert "POST" not in web.split('path == "/api/performance"', 1)[1].split("def do_POST", 1)[0]


def test_missing_ledger_is_empty_and_does_not_refresh(tmp_path):
    web = LiveWebService(tmp_path)

    def refresh():
        raise AssertionError("broker refresh")

    web.refresh = refresh
    body = web.performance()
    assert body["status"] == "empty"
    assert body["realized_usd"] is None
    assert body["win_rate_pct"] is None
    assert "0으로" in body["message"]
    assert "pnl_ledger.json" in body["message"]


def test_ledger_file_is_summarized_and_bad_file_is_an_error(tmp_path):
    web = LiveWebService(tmp_path)
    path = tmp_path / "pnl_ledger.json"
    path.write_text(json.dumps(ledger([one_trade()])), encoding="utf-8")
    body = web.performance()
    assert body["status"] == "ok"
    assert body["source"] == "ledger"
    assert body["file"] == "pnl_ledger.json"
    assert body["count"] == 1
    assert body["realized_usd"] == 1.0
    assert body["fees_usd"] == 0.2
    assert body["fee_share_of_abs_net_pct"] == 20.0
    assert body["win_rate_pct"] == 100.0
    assert body["trailing"]["all_wins"] is True
    assert body["stale"] is False
    assert str(tmp_path) not in json.dumps(body)

    path.write_text("{", encoding="utf-8")
    broken = web.performance()
    assert broken["status"] == "error"
    assert broken["detail"] == "json"
    assert broken["realized_usd"] is None


def test_old_ledger_is_stale_and_fills_are_used_only_without_a_file(tmp_path):
    web = LiveWebService(tmp_path)
    checked = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    (tmp_path / "pnl_ledger.json").write_text(json.dumps(ledger([one_trade()], checked)), encoding="utf-8")
    web.trades = [
        {"at": "2026-12-01T15:00:00+00:00", "symbol": "QQQ", "side": "buy", "qty": 1, "price": 10},
        {"at": "2026-12-02T15:00:00+00:00", "symbol": "QQQ", "side": "sell", "qty": 1, "price": 11},
    ]
    body = web.performance()
    assert body["stale"] is True
    assert body["source"] == "ledger"
    assert body["count"] == 1

    (tmp_path / "pnl_ledger.json").unlink()
    fills = web.performance()
    assert fills["source"] == "fills"
    assert fills["gross_usd"] == 1.0
    assert fills["realized_usd"] is None
    assert fills["fees_known"] is False
    assert fills["stops"]["count"] == 0


def test_symlink_outside_the_state_dir_is_not_read(tmp_path):
    web = LiveWebService(tmp_path)
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir()
    secret = outside / "secret.json"
    secret.write_text(json.dumps(ledger([{
        **one_trade(), "symbol": "LEAK", "net_pnl_usd": 9, "gross_pnl_usd": 9, "fee_usd": 0,
    }])), encoding="utf-8")
    (tmp_path / "pnl_ledger.json").symlink_to(secret)
    body = web.performance()
    assert body["status"] == "error"
    assert body["detail"] == "path"
    assert "LEAK" not in json.dumps(body)
    try:
        resolve_under(tmp_path, "../pnl_ledger.json")
    except InsightError as exc:
        assert exc.code == "path"
    else:
        raise AssertionError("parent path must be rejected")


def test_http_performance_is_read_only(tmp_path):
    web = LiveWebService(tmp_path)
    (tmp_path / "pnl_ledger.json").write_text(json.dumps(ledger([one_trade()])), encoding="utf-8")
    server = PocketHTTPServer(("127.0.0.1", 0), web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(method, path, data=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port)
        body = json.dumps(data).encode() if data is not None else None
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        result = (response.status, response.read())
        connection.close()
        return result

    headers = {
        "Host": f"127.0.0.1:{port}",
        "Content-Type": "application/json",
        "X-Pocket-Token": server.token,
    }
    try:
        ok = call("GET", "/api/performance")
        denied = call("GET", "/api/performance", headers={"Host": "evil.example"})
        posted = call("POST", "/api/performance", {"net_pnl_usd": 1}, headers)
    finally:
        server.shutdown()
        server.server_close()

    assert ok[0] == 200
    payload = json.loads(ok[1])
    assert payload["realized_usd"] == 1.0
    assert payload["source"] == "ledger"
    assert denied[0] == 403
    assert posted[0] == 404
    assert not (tmp_path / "pnl_ledger.json").read_text(encoding="utf-8").startswith('{"net')
