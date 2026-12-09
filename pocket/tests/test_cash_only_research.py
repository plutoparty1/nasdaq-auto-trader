"""Verify the research proxy reflects cash-only entry, without live authority."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import pocket_research as research
from nasdaq_auto_trader.backtest_execution import PendingOrder
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.models import AccountSnapshot, Bar, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.pocket_replay import CashOnlyReplayBook, RankedEntrySelector
from nasdaq_auto_trader.pocket_research_feedback import collect_operations_feedback
from nasdaq_auto_trader.risk import RiskConfig
from tests.test_fee_refresh_recovery import jobs_fixture
from tests.test_pocket_research_feedback import DAY, NOW, screen, snapshot
from tests.test_research_stability import bars


def policy(**overrides):
    return replace(RiskConfig(integer_quantity_enabled=True, min_order_notional=0, min_cash_buffer_pct=.10,
        max_position_pct=.30, max_order_notional=35, risk_per_trade_pct=.01, allow_additional_buy=False,
        estimated_roundtrip_minimum_cost_usd=.11, max_total_exposure_pct=None, cash_only_portfolio=True), **overrides)


def test_cash_policy_replay_ranks_affordable_third_position(monkeypatch):
    candidate = "NEW"
    members = SimpleNamespace(symbols=[SimpleNamespace(symbol=candidate)])
    strategy = SimpleNamespace(decide=lambda symbol, values, position:
        TradeDecision(symbol, "buy", 5, values[-1].close, [], .20))
    mark = Bar(candidate, "2026-11-10", 10, 10, 10, 10, 100_000)
    held = {s: Position(s, 1, 15, 15) for s in ("OLD1", "OLD2")}
    account = AccountSnapshot(70, 100, 70)
    calls = []

    def rank(*args, **kwargs):
        calls.append(kwargs["eligible_symbols"])
        return SimpleNamespace(status="selected", selected_symbols=(candidate,))

    monkeypatch.setattr("nasdaq_auto_trader.pocket_replay.select_symbols", rank)
    legacy = RankedEntrySelector(members, object(), strategy,
        policy(cash_only_portfolio=False, max_total_exposure_pct=.30), PocketSettings())
    opted_in = RankedEntrySelector(members, object(), strategy, policy(), PocketSettings())
    assert legacy({candidate: [mark]}, held, account, mark.timestamp) == ()
    assert opted_in({candidate: [mark]}, held, account, mark.timestamp) == (candidate,)
    assert calls == [frozenset({candidate})]


@pytest.mark.parametrize(("cash", "held_values", "quantity", "price", "reason"), [
    (12, (88,), 1, 5, "cash_reserve_at_fill"),
    (25, (25,), 1, 15, "single_position_limit_at_fill"),
    (100, (40,), 2, 17.48, "per_order_limit_at_fill"),
    (4.99, (95.01,), 1, 5, "insufficient_cash_at_fill"),
    (70, (15, 15), 2, 10, None),
])
def test_replay_fill_keeps_remaining_cash_and_entry_guards(cash, held_values, quantity, price, reason):
    costs = research.ResearchCosts(commission_pct=.003, minimum_commission=.055, quantity_step=1)
    book = CashOnlyReplayBook(cash, costs, max_trade_risk_pct=.01, entry_risk=policy())
    book.positions.update({str(i): Position(str(i), 1, value, value) for i, value in enumerate(held_values)})
    bar = Bar("NEW", "2026-11-10", price, price, price, price, 100_000)
    pending = PendingOrder(OrderRequest("NEW", "buy", type="limit", qty=quantity, limit_price=price),
        TradeDecision("NEW", "buy", 5, price, [], .2), "2026-11-09")
    book._buy(pending, bar, price, 0)
    if reason:
        assert [row.reason for row in book.rejections] == [reason]
        assert book.cash == cash and "NEW" not in book.positions
    else:
        assert len(book.positions) == 3
        assert sum(p.market_value for p in book.positions.values()) == 50  # 50% of initial equity
        assert book.cash == pytest.approx(49.94) and not book.rejections


def test_research_exposes_policy_used_by_historical_proxy():
    fees = SimpleNamespace(commission_rate=.003, tax_rate=.0001, minimum_fee_usd=.02)
    result = research.evaluate({"T": bars()}, AppConfig(risk=policy()), PocketSettings(), fees, capital_usd=137.4)
    assert result["status"] == "completed"
    assert result["portfolio_policy_mode"] == research.CASH_ONLY_PORTFOLIO_POLICY
    assert result["portfolio_policy"] == {"position_limit": None, "total_exposure_limit_pct": None,
        "single_position_limit_pct": .30, "per_order_cap_usd": 35, "trade_risk_pct": .01,
        "cash_buffer_pct": .10, "opening_fill_cash_recheck": True}
    assert result["eligible_for_live"] is False


def test_cached_research_refreshes_when_cash_policy_changes_without_research_during_market(tmp_path, monkeypatch):
    job, clock, scheduled = jobs_fixture(tmp_path, monkeypatch, due=False)
    job.web.service.runtime.config = AppConfig(risk=policy())
    job.tick()
    assert [thread.target.__name__ for thread in scheduled] == ["run"]
    job.state["result"]["portfolio_policy_mode"] = research.CASH_ONLY_PORTFOLIO_POLICY
    clock[0] += 900
    job.tick()
    assert len(scheduled) == 1


def test_feedback_distinguishes_legacy_screen_from_current_cash_capacity(tmp_path):
    current = snapshot()
    current["positions"].append({})
    current["account_budget"].update(cash_only_portfolio=True, max_entry_including_fee_usd=35,
        spendable_cash_usd=96.68, cash_buffer_usd=13.74, purchase_cash_usd=82.94,
        remaining_total_exposure_usd=None, position_slot_limit=None)
    screen(tmp_path, screen_status="skipped_no_entry_capacity", screen_complete=False,
        cash_affordable_count=None, rows=[], held_positions=2, position_slot_limit=2,
        entry_capacity_reasons=["entry_position_slots_full"])
    result = collect_operations_feedback(tmp_path, current, now=NOW, market_date=DAY)
    assert result["latest_cash_screen"]["status"] == "skipped_no_entry_capacity"
    assert result["latest_cash_screen"]["matches_active_portfolio_policy"] is False
    assert "latest_cash_screen_skipped_by_entry_capacity" not in result["diagnostics"]
    capacity = result["account_capacity"]
    assert capacity["positions"] == 3 and capacity["position_limit"] is None
    assert capacity["remaining_total_exposure_usd"] is None
    assert capacity["purchase_cash_usd"] == 82.94 and capacity["max_entry_including_fee_usd"] == 35
    assert not capacity["observed_constraints"]
