from dataclasses import replace
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import automatic_selection as selection
from nasdaq_auto_trader.models import AccountSnapshot, Position
from nasdaq_auto_trader.pocket_policy import POCKET_MAX_OPEN_POSITIONS, PocketSettings
from nasdaq_auto_trader.pocket_replay import RankedEntrySelector
from tests.test_cash_first_selection import request_for, selection_request


def live_request(selection_request, monkeypatch, positions, account):
    request, client = request_for(selection_request, monkeypatch, ["AAPL"])
    resolve = selection.resolve_strategy
    monkeypatch.setattr(selection, "resolve_strategy", lambda _mode, paths: resolve("paper", paths))
    return replace(request, config=replace(request.config, mode="live"),
                   entry_context=replace(request.entry_context, positions=positions, account=account)), client


def position(symbol, value):
    return Position(symbol, 1, value, value)


@pytest.mark.parametrize("positions,expected", [
    ({"AACI": position("AACI", 30.315), "AXIN": position("AXIN", 10.4005)},
     ("entry_position_slots_full", "entry_capacity_below_minimum_price")),
    ({"ONE": position("ONE", 40.7155)}, ("entry_capacity_below_minimum_price",)),
    ({"ONE": position("ONE", 5), "TWO": position("TWO", 5)}, ("entry_position_slots_full",)),
])
def test_existing_limits_can_skip_provider_scan_without_claiming_a_complete_screen(
        selection_request, monkeypatch, positions, expected):
    request, client = live_request(selection_request, monkeypatch, positions, AccountSnapshot(96.68, 137.3955, 96.68))
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == "no_trade" and result.report.blocked_reasons == expected
    assert not result.report.selected_symbols and not client.events
    report = request.market_data.cash_universe_report
    assert report["screen_status"] == "skipped_no_entry_capacity"
    assert not report["screen_complete"] and report["cash_affordable_count"] is None
    assert report["error"] is None and not report["rows"]
    if len(expected) == 2:
        assert report["entry_capacity_usd"] == pytest.approx(.50315)


def test_recovered_capacity_returns_to_the_existing_quote_and_cash_checks(selection_request, monkeypatch):
    account = AccountSnapshot(96.68, 137.3955, 96.68)
    request, client = live_request(selection_request, monkeypatch,
        {"AACI": position("AACI", 30.315), "AXIN": position("AXIN", 10.4005)}, account)
    selection.prepare_automatic_selection(request)
    assert not client.events
    new_context = replace(request.entry_context, positions={"AXIN": position("AXIN", 10.4005)},
                          account=AccountSnapshot(126.995, 137.3955, 126.995))
    selection.prepare_automatic_selection(replace(request, entry_context=new_context))
    assert client.events[0] == ("screen", 126.995)
    assert ("quote", "AAPL") in client.events and ("capacity", "AAPL") in client.events
    assert request.market_data.cash_universe_report["screen_complete"]


def test_daily_replay_does_not_rank_a_third_position():
    from nasdaq_auto_trader.risk import RiskConfig
    snapshot = SimpleNamespace(symbols=(SimpleNamespace(symbol="CAND"),))
    def fail(*_): raise AssertionError("A third entry should not reach strategy scoring")
    selector = RankedEntrySelector(snapshot, object(), SimpleNamespace(decide=fail), RiskConfig(), PocketSettings())
    positions = {str(i): position(str(i), 1) for i in range(POCKET_MAX_OPEN_POSITIONS)}
    assert selector({"CAND": (SimpleNamespace(timestamp="20261110", close=5.5, volume=100),)}, positions,
                    AccountSnapshot(98, 100, 98), "20261110") == ()
    assert selector.evaluations == 1 and selector.selected_cycles == 0
