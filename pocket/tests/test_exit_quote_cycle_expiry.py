"""A held quote may expire while the engine is loading bars or ranking entries."""
from datetime import timedelta

import pytest

from tests.test_holding_exit_policy import Market, NOW, apac_data, engine, quote


class TimedMarket(Market):
    def __init__(self, first, reread, *, bar_delay=0, final=None):
        super().__init__()
        self.responses = [first, reread, final or reread]
        self.reads = 0
        self.bar_delay = bar_delay

    def get_best_quote(self, symbol):
        item = self.responses[self.reads]
        self.reads += 1
        if isinstance(item, Exception):
            raise item
        return item

    def get_stock_bars(self, *args, **kwargs):
        self.now += timedelta(seconds=self.bar_delay)
        return super().get_stock_bars(*args, **kwargs)


@pytest.mark.parametrize("age,first_bid,new_bid,action", [
    (50, 10.27, 9.98, "sell"),
    (35, 9.98, 10.30, "hold"),
])
def test_quote_that_expires_while_loading_bars_reprices_full_exit(tmp_path, age, first_bid, new_bid, action):
    earlier = NOW - timedelta(seconds=age)
    ready = NOW + timedelta(seconds=29)
    market = TimedMarket(quote(earlier, first_bid, first_bid + .01),
                         quote(ready, new_bid, new_bid + .01), bar_delay=29)
    result = engine(tmp_path, market).run_once()[0]
    assert result["decision"].action == action and result["decision"].latest_price == new_bid
    evidence = result["exit_evidence"]
    assert evidence["expired_quote_timestamp"] == earlier.isoformat()
    assert evidence["quote"]["bid"] == new_bid
    if action == "sell":
        assert result["decision"].reasons == ["fixed_stop_loss"]
        assert result["response"]["status"] == "dry_run" and evidence["final_order"]["limit_price"] == new_bid
        assert market.reads == 3  # Initial, reprice, mandatory final sell validation.
    else:
        assert result["order"] is None and market.reads == 2


def test_preselection_quote_expires_during_candidate_scan(tmp_path):
    earlier = NOW - timedelta(seconds=50)
    ready = NOW + timedelta(seconds=29)
    market = TimedMarket(quote(earlier, 10.27, 10.28), quote(ready, 9.98, 9.99),
                         final=quote(ready, 10.30, 10.31))
    trader = engine(tmp_path, market)
    positions = trader._prepare_exit_positions(market.positions)
    bars = {"APAC": apac_data()[0]}
    assert trader._protective_exit_symbols(bars, positions) == []
    market.now = ready
    result = trader._run_rule_decision_cycle(bars, market.get_account(), positions)[0]
    assert result["decision"].reasons == ["fixed_stop_loss"]
    assert result["response"]["reason"] == "exit_signal_changed" and market.reads == 3
    assert "final_order" not in result["exit_evidence"]


@pytest.mark.parametrize("first_age,second,expected,reads", [
    (61, quote(), "exit_quote_stale", 1),
    (50, quote(NOW - timedelta(seconds=50)), "exit_quote_stale", 2),
    (50, quote(NOW, 10.2, 10.1), "exit_quote_crossed", 2),
    (50, OSError("read failed"), "exit_quote_unavailable", 2),
])
def test_initially_invalid_and_failed_reread_never_sell(tmp_path, first_age, second, expected, reads):
    market = TimedMarket(quote(NOW - timedelta(seconds=first_age), 9.98, 9.99), second, bar_delay=29)
    result = engine(tmp_path, market).run_once()[0]
    assert result["decision"].action == "hold" and result["order"] is None
    assert expected in result["decision"].reasons
    assert result["exit_diagnostics"].price_source == "unavailable"
    assert market.reads == reads


def test_second_expiry_in_same_cycle_does_not_repeat_quote_reads(tmp_path):
    ready = NOW + timedelta(seconds=29)
    market = TimedMarket(quote(NOW - timedelta(seconds=50)), quote(ready))
    trader = engine(tmp_path, market)
    positions = trader._prepare_exit_positions(market.positions)
    bars = {"APAC": apac_data()[0]}
    market.now = ready
    assert trader._protective_exit_symbols(bars, positions) == []
    market.now += timedelta(seconds=61)
    result = trader._run_rule_decision_cycle(bars, market.get_account(), positions)[0]
    assert result["decision"].reasons == ["exit_quote_stale"]
    assert result["order"] is None and market.reads == 2
