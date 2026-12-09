from dataclasses import replace
from datetime import datetime

import pytest

import nasdaq_auto_trader.automatic_selection as selection
from nasdaq_auto_trader.cash_first_selection import screen_dollar_volume
from nasdaq_auto_trader.pocket_market import CachedMarket
from tests.test_cash_first_selection import request_for, selection_request


def test_turnover_rank_cash_changes_and_restart_share_one_fair_pass(selection_request, monkeypatch, tmp_path):
    symbols = ["AAPL", "AMZN", "GOOG", "MSFT"]
    request, client = request_for(selection_request, monkeypatch, symbols, batch=2)
    turn = {"MSFT": 400, "GOOG": 300, "AMZN": 200, "AAPL": 100}
    search = client.get_cash_price_universe

    def screener(names, cash):
        return [dict(row, volume=turn[row["symbol"]]) for row in search(names, cash)]

    monkeypatch.setattr(client, "get_cash_price_universe", screener)
    market = request.market_data
    market.cash_report_path = tmp_path / "cash-universe.json"
    selection.prepare_automatic_selection(request)
    assert market.cash_universe_report["batch_symbols"] == ["MSFT", "GOOG"]
    assert len(market.cash_universe_report["rows"]) == 4

    restarted = CachedMarket(client, market.settings, 20)
    restarted.cash_report_path = market.cash_report_path
    # A transient failed screen can replace the displayed report on restart.
    restarted.cash_universe_report = {"error": "cash_screen_unavailable_or_incomplete"}
    restarted.save_cash_report()
    account = replace(request.entry_context.account, cash=62.69, buying_power=62.69)
    request = replace(request, market_data=restarted, entry_context=replace(request.entry_context, account=account))
    selection.prepare_automatic_selection(request)
    assert restarted.cash_universe_report["batch_symbols"] == ["AMZN", "AAPL"]
    assert restarted.cash_universe_report["evaluated_in_pass"] == 4
    assert ("screen", 62.69) in client.events
    selection.prepare_automatic_selection(request)
    assert restarted.cash_universe_report["batch_symbols"] == ["MSFT", "GOOG"]
    assert restarted.cash_universe_report["evaluated_in_pass"] == 2


def test_new_candidates_cannot_displace_waiting_symbols_and_removed_names_are_skipped():
    market = CachedMarket(None, None, 100)
    batch = market.cash_batch("day", ["AAA", "BBB", "CCC", "DDD"], 1)
    assert batch == ["AAA"]
    market.cash_evaluated.update(batch)
    batch = market.cash_batch("day", ["NEW", "AAA", "BBB", "DDD"], 2)
    assert batch == ["BBB", "DDD"]
    market.cash_evaluated.update(batch)
    assert market.cash_batch("day", ["NEW2", "NEW", "AAA", "DDD"], 2) == ["NEW", "NEW2"]


def test_rotation_uses_us_date_across_utc_midnight(selection_request, monkeypatch):
    request, _ = request_for(selection_request, monkeypatch, ["AAPL", "AMZN", "GOOG"], batch=1)
    for timestamp, expected in [("2026-11-17T23:59:00+00:00", "AAPL"),
                                ("2026-11-18T00:01:00+00:00", "AMZN"),
                                ("2026-11-18T15:00:00+00:00", "AAPL")]:
        selection.prepare_automatic_selection(replace(request, now=datetime.fromisoformat(timestamp)))
        assert request.market_data.cash_universe_report["batch_symbols"] == [expected]


@pytest.mark.parametrize("contents", ["{", "null", '{"scan_progress":{"identity":"x","queue":[{}],"evaluated":[]}}'])
def test_unreadable_and_legacy_reports_start_new_pass(tmp_path, contents):
    market = CachedMarket(None, None, 20)
    market.cash_report_path = tmp_path / "cash-universe.json"
    market.cash_report_path.write_text(contents, encoding="utf-8")
    assert market.cash_batch("x", ["MSFT", "AAA"], 1) == ["MSFT"]


@pytest.mark.parametrize("volume", [None, -9, 0, "unavailable", float("nan"), float("inf"), 1e308])
def test_unusable_turnover_is_zero_and_still_eligible(volume):
    assert screen_dollar_volume(20, volume) == 0.0
