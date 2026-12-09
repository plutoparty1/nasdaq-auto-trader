"""Cash-only mode across selection, sizing and the final read-only order check."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import automatic_selection as selection
from nasdaq_auto_trader.account_budget import AccountBudget
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_policy import BudgetRiskManager, PocketSettings, cents
from nasdaq_auto_trader.risk import RiskConfig
from tests.test_live_entry_capacity_shortcut import live_request, selection_request


CASH_ONLY = RiskConfig(integer_quantity_enabled=True, max_position_pct=.30,
    max_total_exposure_pct=None, cash_only_portfolio=True, risk_per_trade_pct=.01,
    max_order_notional=35, min_order_notional=1,
    estimated_roundtrip_cost_pct=.008, estimated_roundtrip_minimum_cost_usd=.11)
ACCOUNT = AccountSnapshot(96.68, 137.3955, 96.68)
HELD = {"AACI": Position("AACI", 3, 30.315, 10.12),
        "AXIN": Position("AXIN", 1, 10.4005, 10.37)}


def final_gate(tmp_path, monkeypatch, *, account=ACCOUNT, positions=None, amount=1000,
               capacity_qty=100, pending=(), loss_reason="", risk=CASH_ONLY,
               consent=True, fee_available=True):
    web = LiveWebService(tmp_path)
    web.service = SimpleNamespace(runtime=SimpleNamespace(config=SimpleNamespace(risk=risk)))
    web.settings = lambda: PocketSettings()
    web.account_id = "isolated-test-account"
    web.schedule = SimpleNamespace(status=lambda: {"enabled": consent})
    web._original_order_check = lambda _: ""
    state = {"account": account, "positions": positions or {}, "pending": pending,
             "amount": amount, "capacity_qty": capacity_qty}
    events = []

    def loss(account_id, equity, _period, now):
        assert account_id == web.account_id and now.tzinfo is not None
        events.append(("loss", equity))
        return loss_reason

    web.store.loss_block = loss
    client = SimpleNamespace(
        get_account=lambda refresh: events.append(("account", refresh)) or state["account"],
        list_positions=lambda refresh: events.append(("positions", refresh)) or state["positions"],
        list_open_orders=lambda: events.append(("pending",)) or state["pending"],
        get_overseas_buy_capacity=lambda symbol, price: events.append(("capacity", symbol, price)) or {
            "available_amount": state["amount"], "available_quantity": state["capacity_qty"]})

    def make_client(runtime, *, read_only):
        assert runtime is web.service.runtime and read_only is True
        return client

    monkeypatch.setattr("nasdaq_auto_trader.production_checks.make_client", make_client)
    monkeypatch.setattr("nasdaq_auto_trader.production_fees.load_fee_schedule", lambda _:
        SimpleNamespace(commission_rate=.003, minimum_fee_usd=.02) if fee_available else None)
    return web, state, events


def buy(qty=1, price=6, symbol="NEW"):
    return OrderRequest(symbol, "buy", type="limit", qty=qty, limit_price=price)


@pytest.mark.parametrize("positions", [HELD, {
    "ONE": Position("ONE", 1, 10.0, 10.0),
    "TWO": Position("TWO", 1, 10.0, 10.0),
    "THREE": Position("THREE", 1, 10.0, 10.0),
    "FOUR": Position("FOUR", 1, 10.7155, 10.7155),
}])
def test_cash_only_sized_order_can_add_another_symbol_over_old_aggregate_cap(
        tmp_path, monkeypatch, positions):
    web, _, events = final_gate(tmp_path, monkeypatch, positions=positions)
    manager = BudgetRiskManager(CASH_ONLY, PocketSettings())
    order = manager.build_order(TradeDecision("NEW", "buy", 8, 6, [], .18), ACCOUNT, None, 6)
    assert order is not None and order.qty > 0
    entry = order.qty * order.limit_price
    debit = entry + cents(max(entry * .003, .02), up=True)
    assert sum(p.market_value for p in positions.values()) + debit > ACCOUNT.equity * .30
    assert debit <= min(35, ACCOUNT.cash - ACCOUNT.equity * .10, ACCOUNT.equity * .30)
    assert web._order_check(order) == ""
    assert events == [("account", True), ("positions", True), ("pending",),
                      ("capacity", "NEW", 6), ("loss", ACCOUNT.equity)]
    legacy = replace(CASH_ONLY, cash_only_portfolio=False, max_total_exposure_pct=.30)
    web.service.runtime.config.risk = legacy
    assert web._order_check(order) == "pocket_budget_exceeded"


def test_cash_only_budget_distinguishes_portfolio_ceiling_from_order_ceiling():
    risk = BudgetRiskManager(CASH_ONLY, PocketSettings()).config
    budget = AccountBudget.from_account(ACCOUNT)
    view = budget.view(risk, exposure_usd=40.7155)
    assert view["mode"] == "account_cash" and view["cash_only_portfolio"] is True
    assert view["aggregate_exposure_cap_applied"] is False
    assert view["remaining_total_exposure_usd"] is None
    assert view["purchase_cash_usd"] == pytest.approx(82.94045)
    assert view["max_entry_including_fee_usd"] == 35
    assert budget.view(risk, pending=True, exposure_usd=40.7155)["max_entry_including_fee_usd"] == 0


@pytest.mark.parametrize("account,amount,capacity_qty,order,expected", [
    # Broker cash amount must cover rounded fees, even with a larger quantity allowance.
    (AccountSnapshot(30, 100, 30), 10.00, 10, buy(price=10), "pocket_budget_exceeded"),
    (AccountSnapshot(30, 100, 30), 10.03, 10, buy(price=10), ""),
    # Reserve reduces actual spending cash independently of broker buying power.
    (AccountSnapshot(20.02, 100, 1000), 1000, 10, buy(price=10), "pocket_budget_exceeded"),
    (AccountSnapshot(20.04, 100, 1000), 1000, 10, buy(price=10), ""),
    (AccountSnapshot(0, 100, 1000), 1000, 100, buy(), "pocket_budget_exceeded"),
    (AccountSnapshot(80, 100, 80), 100, 1, buy(qty=2), "pocket_budget_exceeded"),
    (AccountSnapshot(80, 100, 80), 100, 2, buy(qty=2), ""),
    # Per-order and single-position caps survive removal of the aggregate cap.
    (AccountSnapshot(180, 200, 180), 180, 20, buy(qty=2, price=18), "pocket_budget_exceeded"),
    (AccountSnapshot(180, 200, 180), 180, 20, buy(qty=2, price=17.5), "pocket_budget_exceeded"),
    (AccountSnapshot(80, 100, 80), 80, 20, buy(qty=2, price=16), "pocket_budget_exceeded"),
])
def test_cash_only_final_gate_still_enforces_real_cash_fee_and_other_limits(
        tmp_path, monkeypatch, account, amount, capacity_qty, order, expected):
    web, _, _ = final_gate(tmp_path, monkeypatch, account=account, amount=amount,
                          capacity_qty=capacity_qty)
    assert web._order_check(order) == expected


def test_cash_reduction_and_pending_order_are_rechecked_after_a_valid_plan(tmp_path, monkeypatch):
    web, state, events = final_gate(tmp_path, monkeypatch, positions=HELD)
    order = buy(qty=2)
    assert web._order_check(order) == ""
    state["account"] = AccountSnapshot(5, 45.7155, 96.68)
    assert web._order_check(order) == "pocket_budget_exceeded"
    state["account"] = ACCOUNT
    state["pending"] = [SimpleNamespace(side="sell")]
    events.clear()
    assert web._order_check(order) == "pocket_pending_orders"
    assert events == [("account", True), ("positions", True), ("pending",)]


def test_cash_only_keeps_owned_symbol_prohibition_and_loss_latch(tmp_path, monkeypatch):
    web, _, events = final_gate(tmp_path, monkeypatch, positions=HELD,
                               loss_reason="pocket_loss_or_period_limit")
    assert web._order_check(buy(symbol="AACI")) == "pocket_budget_exceeded"
    assert not any(name == "loss" for name, *_ in events)
    assert web._order_check(buy()) == "pocket_loss_or_period_limit"
    assert events[-1] == ("loss", ACCOUNT.equity)
    # Existing protective sell path does not consume cash or query buy capacity.
    events.clear()
    assert web._order_check(OrderRequest("AACI", "sell", qty=3)) == ""
    assert not events


@pytest.mark.parametrize("order", [buy(qty=1.5), buy(qty=0), buy(qty=None), buy(qty=True),
                                  buy(qty=float("nan")), buy(price=True), buy(price=4.99),
                                  buy(price=20.01), buy(price=float("inf"))])
def test_invalid_buy_size_or_price_is_rejected_before_account_reads(tmp_path, monkeypatch, order):
    web, _, events = final_gate(tmp_path, monkeypatch)
    assert web._order_check(order) == "pocket_price_or_quantity"
    assert not events


@pytest.mark.parametrize("consent,fee_available,expected", [
    (False, True, "pocket_recurring_consent_required"),
    (True, False, "pocket_fee_required"),
])
def test_cash_only_cannot_skip_consent_or_fee_verification(
        tmp_path, monkeypatch, consent, fee_available, expected):
    web, _, events = final_gate(tmp_path, monkeypatch, consent=consent, fee_available=fee_available)
    assert web._order_check(buy()) == expected
    assert not events


def test_two_held_cash_only_snapshot_reaches_existing_selection_checks(selection_request, monkeypatch):
    request, client = live_request(selection_request, monkeypatch, HELD, ACCOUNT)
    legacy = selection.prepare_automatic_selection(request)
    assert legacy.report.status == "no_trade"
    assert "entry_position_slots_full" in legacy.report.blocked_reasons
    assert not client.events
    risk = replace(request.config.risk, cash_only_portfolio=True, max_total_exposure_pct=None)
    result = selection.prepare_automatic_selection(replace(request, config=replace(request.config, risk=risk)))
    assert result.report.selected_symbols == ("AAPL",), result.report.warnings
    assert result.risk_limits.max_total_exposure_pct is None
    assert client.events[0] == ("screen", ACCOUNT.cash)
    assert ("quote", "AAPL") in client.events and ("capacity", "AAPL") in client.events
    assert request.market_data.cash_universe_report["screen_complete"]
