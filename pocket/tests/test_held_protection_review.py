import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from nasdaq_auto_trader.live_authorization import broker_authorization_digest
from nasdaq_auto_trader.quant_data.symbol_selector import blocked_selection_report_without_snapshot
from nasdaq_auto_trader.selection_presenter import selection_report_summary
from tests.test_auto_symbol_engine import _write_paper_strategy
from tests.test_holding_exit_policy import Market, NOW, POSITION, apac_data, engine, quote


class HeldMarket(Market):
    def __init__(self, quotes):
        super().__init__()
        self.quotes = quotes
        self.positions = {name: replace(POSITION, symbol=name) for name in quotes}

    def get_best_quote(self, symbol):
        timestamp, price = self.quotes[symbol]
        return quote(timestamp, price, price + .01, code=symbol)

    def get_stock_bars(self, symbols, *args, **kwargs):
        bars, _ = apac_data()
        return {name: [replace(bar, symbol=name) for bar in bars] for name in symbols}


def automatic(tmp_path, quotes):
    trader = engine(tmp_path, HeldMarket(quotes))
    trader.trading_settings = replace(trader.trading_settings, auto_symbol_selection_enabled=True)
    _write_paper_strategy(trader.strategy_artifact_paths)
    return trader


def audit(trader):
    path = trader.strategy_artifact_paths.audit_log_path
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def review(trader):
    records = [row for row in audit(trader) if row["event_type"] == "held_protection_review"]
    assert len(records) == 1
    assert records[0]["timestamp"] == records[0]["payload"]["checked_at"]
    return records[0]["payload"]


def test_stale_and_fresh_holdings_are_reviewed_once_without_becoming_entry_candidates(tmp_path):
    trader = automatic(tmp_path, {"STALE": (NOW - timedelta(minutes=8), 9), "FRESH": (NOW, 10.27)})
    with patch("nasdaq_auto_trader.engine_automatic_cycle.prepare_production_automatic_selection") as select:
        results = trader.run_once()
    select.assert_not_called()
    assert all(row["order"] is None for row in results)
    assert trader.last_selection_report.selected_symbols == ()
    assert "신규 매수 조회를 보류" in selection_report_summary(trader.last_selection_report)
    snap = review(trader)
    assert snap["schema"] == 1 and snap["account_digest"] == broker_authorization_digest(trader.config)
    assert snap["entry_screen_deferred"] and snap["entry_defer_reasons"] == ["held_quote_unavailable"]
    assert [(r["symbol"], r["action"], r["quote_status"]) for r in snap["positions"]] == [
        ("STALE", "hold", "exit_quote_stale"), ("FRESH", "hold", "fresh")]
    assert snap["positions"][1]["quote_at"] == NOW.isoformat()
    assert [e["payload"]["symbol"] for e in audit(trader) if e["event_type"] == "operational_decision"] == ["STALE"]


def test_valid_stop_is_processed_before_writing_summary_even_with_unpriced_holding(tmp_path):
    trader = automatic(tmp_path, {"STALE": (NOW - timedelta(minutes=8), 9), "STOP": (NOW, 9.98)})
    with patch("nasdaq_auto_trader.engine_automatic_cycle.prepare_production_automatic_selection") as select:
        results = trader.run_once()
    select.assert_not_called()
    sells = [row for row in results if row["order"] is not None]
    assert len(sells) == 1 and sells[0]["order"].symbol == "STOP" and sells[0]["order"].side == "sell"
    assert sells[0]["response"]["status"] == "dry_run"
    assert audit(trader)[-1]["event_type"] == "held_protection_review"
    assert review(trader)["entry_defer_reasons"] == ["protective_sell_priority", "held_quote_unavailable"]


def test_fresh_holding_review_does_not_report_a_protection_deferral_when_selection_runs(tmp_path):
    trader = automatic(tmp_path, {"FRESH": (NOW, 10.27)})
    result = SimpleNamespace(report=blocked_selection_report_without_snapshot("test_selector_block"),
                             risk_limits=None, daily_loss_breached=False)
    with patch("nasdaq_auto_trader.engine_automatic_cycle.prepare_production_automatic_selection",
               return_value=result) as select:
        assert trader.run_once() == []
    select.assert_called_once()
    snap = review(trader)
    assert not snap["entry_screen_deferred"] and snap["entry_defer_reasons"] == []
    assert snap["positions"][0]["action"] == "hold"


def test_global_holding_state_uncertainty_keeps_new_buy_selection_deferred(tmp_path):
    trader = automatic(tmp_path, {"FRESH": (NOW, 10.27)})
    (tmp_path / "holding_exit_state.json").write_text("invalid", encoding="utf-8")
    with patch("nasdaq_auto_trader.engine_automatic_cycle.prepare_production_automatic_selection") as select:
        results = trader.run_once()
    select.assert_not_called()
    assert all(row["order"] is None for row in results)
    snap = review(trader)
    assert snap["entry_screen_deferred"] and snap["entry_defer_reasons"] == ["holding_exit_state_unavailable"]
    assert snap["positions"][0]["quote_status"] == "fresh"
