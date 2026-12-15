from __future__ import annotations

import http.client
import json
import threading
from datetime import datetime

from nasdaq_auto_trader.performance_insights import comparison_document, normalize_run
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.web import PocketHTTPServer

PAPER = {
    "symbol": "QQQ",
    "timeframe": "60",
    "bars": 640,
    "setups": 28,
    "trades": 2,
    "wins": 1,
    "losses": 1,
    "scratches": 0,
    "open_positions": 0,
    "win_rate": 0.5,
    "realized_pnl": 361.53,
    "total_pnl": 361.53,
    "ending_equity": 100361.53,
    "max_drawdown": 223.27,
    "max_drawdown_pct": 0.222,
    "approve_count": 0,
    "veto_count": 26,
    "reduce_size_count": 2,
    "halt_rejections": 0,
    "submitted_orders": 0,
    "live_trading_touched": False,
    "closed_bars_only": True,
    "journal_path": "/tmp/should-not-leak/journal.jsonl",
    "schema": "ai-agent-lens/v1",
}

BACKTEST = {
    "symbol": "QQQ",
    "timeframe": "60",
    "trades": 4,
    "wins": 1,
    "losses": 3,
    "win_rate": 0.25,
    "realized_pnl": 100.0,
    "max_drawdown": 40,
    "max_drawdown_pct": 1.5,
    "approve_count": 1,
    "veto_count": 3,
    "reduce_size_count": 0,
    "submitted_orders": 0,
    "live_trading_touched": False,
}


def test_normalize_keeps_paper_report_fields_and_drops_paths():
    run = normalize_run(PAPER, "paper")
    assert run["win_rate_pct"] == 50.0
    assert run["realized_pnl_usd"] == 361.53
    assert normalize_run({**PAPER, "fees_usd": 1.44}, "paper")["fees_usd"] == 1.44
    assert normalize_run({**PAPER, "fees_usd": 1.44}, "paper")["fee_share_of_abs_pnl_pct"] == 0.4
    assert normalize_run({**PAPER, "realized_pnl": -3.43, "fees_usd": 1.44}, "paper")["fee_share_of_abs_pnl_pct"] == 42.0
    assert normalize_run({**PAPER, "realized_pnl": 0, "fees_usd": 1}, "paper")["fee_share_of_abs_pnl_pct"] is None
    assert normalize_run(PAPER, "paper")["fee_share_of_abs_pnl_pct"] is None
    assert run["max_drawdown_pct"] == 0.222
    assert run["veto_count"] == 26
    assert run["reduce_size_count"] == 2
    assert run["warning"] is None
    assert normalize_run({**PAPER, "stage": 1}, "paper")["stage"] == 1
    later = normalize_run({**PAPER, "stage": 2}, "paper")
    assert "실행하지 않습니다" in later["warning"]
    assert "journal_path" not in run
    assert "/tmp" not in json.dumps(run)


def test_missing_reports_stay_empty_and_one_side_is_partial(tmp_path):
    empty = comparison_document([tmp_path])
    assert empty["status"] == "empty"
    assert empty["paper"] is None
    assert empty["backtest"] is None
    assert empty["delta"] is None
    (tmp_path / "ai_agent_lens_paper_report.json").write_text(json.dumps(PAPER), encoding="utf-8")
    partial = comparison_document([tmp_path])
    assert partial["status"] == "partial"
    assert partial["paper"]["trades"] == 2
    assert partial["backtest"] is None
    assert partial["delta"] is None


def test_both_reports_show_a_delta_without_running_a_simulation(tmp_path):
    web = LiveWebService(tmp_path)

    def refresh():
        raise AssertionError("broker refresh")

    web.refresh = refresh
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "ai_agent_lens_paper_report.json").write_text(json.dumps(PAPER), encoding="utf-8")
    (tmp_path / "reports" / "backtest_report.json").write_text(json.dumps(BACKTEST), encoding="utf-8")
    body = web.comparison()
    assert body["status"] == "ok"
    assert body["delta"]["realized_pnl_usd"] == 261.53
    assert body["delta"]["max_drawdown_usd"] == 183.27
    assert body["delta"]["win_rate_pct"] == 25.0
    assert body["paper"]["approve_count"] == 0
    assert datetime.fromisoformat(body["paper"]["file_mtime"]).tzinfo is not None
    assert "journal" not in json.dumps(body)


def test_ending_equity_delta_needs_both_reports(tmp_path):
    (tmp_path / "paper_report.json").write_text(json.dumps({**PAPER, "ending_equity": 100}), encoding="utf-8")
    (tmp_path / "backtest_report.json").write_text(json.dumps({**BACKTEST, "ending_equity": 80}), encoding="utf-8")
    assert comparison_document([tmp_path])["delta"]["ending_equity_usd"] == 20
    (tmp_path / "backtest_report.json").write_text(json.dumps(BACKTEST), encoding="utf-8")
    assert "ending_equity_usd" not in comparison_document([tmp_path])["delta"]


def test_fee_delta_needs_fees_on_both_reports(tmp_path):
    (tmp_path / "paper_report.json").write_text(json.dumps({**PAPER, "fees_usd": 1.5}), encoding="utf-8")
    (tmp_path / "backtest_report.json").write_text(json.dumps({**BACKTEST, "fees_usd": 0.5}), encoding="utf-8")
    assert comparison_document([tmp_path])["delta"]["fees_usd"] == 1
    (tmp_path / "backtest_report.json").write_text(json.dumps(BACKTEST), encoding="utf-8")
    assert "fees_usd" not in comparison_document([tmp_path])["delta"]


def test_comparison_symlink_outside_the_state_dir_is_not_read(tmp_path):
    outside = tmp_path.parent / f"outside-compare-{tmp_path.name}"
    outside.mkdir()
    secret = outside / "secret.json"
    secret.write_text(json.dumps({**PAPER, "symbol": "LEAK"}), encoding="utf-8")
    (tmp_path / "paper_report.json").symlink_to(secret)
    body = comparison_document([tmp_path])
    assert body["status"] == "error"
    assert body["detail"] == "path"
    assert body["paper"] is None
    assert "LEAK" not in json.dumps(body)


def test_live_order_flag_is_visible_and_http_stays_read_only(tmp_path):
    flagged = dict(PAPER, live_trading_touched=True, submitted_orders=1)
    run = normalize_run(flagged, "paper")
    assert "실주문" in run["warning"]
    (tmp_path / "paper_report.json").write_text("{", encoding="utf-8")
    broken = comparison_document([tmp_path])
    assert broken["status"] == "error"
    assert broken["paper"]["detail"] == "json"

    web = LiveWebService(tmp_path)
    (tmp_path / "paper_report.json").write_text(json.dumps(PAPER), encoding="utf-8")
    (tmp_path / "backtest_report.json").write_text(json.dumps(BACKTEST), encoding="utf-8")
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

    headers = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-Pocket-Token": server.token}
    try:
        ok = call("GET", "/api/comparison")
        denied = call("GET", "/api/comparison", headers={"Host": "evil.example"})
        posted = call("POST", "/api/comparison", {"realized_pnl": 1}, headers)
    finally:
        server.shutdown()
        server.server_close()
    assert ok[0] == 200
    assert json.loads(ok[1])["paper"]["realized_pnl_usd"] == 361.53
    assert denied[0] == 403
    assert posted[0] == 404
