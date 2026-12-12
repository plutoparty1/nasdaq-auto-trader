from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.engine_orders import EngineOrderMixin
from nasdaq_auto_trader.etf_core_mode import (
    ALREADY_HELD, CATASTROPHE_STOP, ENTRY, HOLD, INSUFFICIENT_CASH, MONTHLY_CAP, REENTRY_COOLDOWN,
    SYMBOL_BLOCKED,
    EtfCoreOrderLedger, affordable_whole_shares, buy_gate, core_symbols,
)
from nasdaq_auto_trader.models import AccountSnapshot, Bar, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig

LEGACY = replace(StrategyConfig(), stop_loss_pct=0.03, take_profit_pct=0.05,
                 trailing_stop_activation_pct=0.02, trailing_stop_pct=0.01)
ON = replace(LEGACY, etf_core_mode_enabled=True)
NOW = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)


def bars(closes, symbol="TST", spread=0.04):
    return [Bar(symbol, f"2026-01-{i:03d}", c, c * (1 + spread / 2), c * (1 - spread / 2), c, 1_000_000)
            for i, c in enumerate(closes)]


def uptrend(n=260, start=10.0, step=0.004):
    return [start * (1 + step) ** i for i in range(n)]


def buy_order(symbol="SPYM", qty=1.0, price=80.0):
    return OrderRequest(symbol=symbol, side="buy", type="limit", qty=qty, limit_price=price)


class FakeEngine(EngineOrderMixin):
    def __init__(self, strategy, settings=None, held_minutes=None, ledger=None):
        self.config = SimpleNamespace(strategy=strategy)
        self.trading_settings = settings
        self.trading_session_state = SimpleNamespace(held_minutes=lambda _s, _n: held_minutes)
        self._clock = lambda: NOW
        self._etf_core_order_ledger = ledger or EtfCoreOrderLedger()


# 1. default off: legacy behaviour untouched
def test_defaults_off_and_legacy_unchanged():
    cfg = StrategyConfig()
    assert cfg.etf_core_mode_enabled is False
    assert cfg.etf_core_symbols == ("SPYM",)
    assert cfg.etf_core_fee_rate == 0.0045
    assert cfg.etf_core_max_orders_per_month == 2
    assert cfg.etf_core_hold_without_tight_stops is True
    assert TradingSettings().etf_core_mode_enabled is False
    data = bars(uptrend())
    explicit_off = replace(LEGACY, etf_core_mode_enabled=False, etf_core_symbols=("TST",))
    assert TechnicalStrategy(LEGACY).decide("TST", data, None) == \
        TechnicalStrategy(explicit_off).decide("TST", data, None)
    assert TechnicalStrategy(LEGACY).decide("TST", data, None).action == "buy"
    # tight stops still fire for anything when the mode is off
    held = Position("SPYM", 1, 96.9, 100.0, 100.0)
    assert TechnicalStrategy(LEGACY).decide("SPYM", bars(uptrend(), "SPYM"), held).reasons == ["fixed_stop_loss"]
    order = buy_order("TST")
    assert buy_gate(LEGACY, "TST", order, 80.0, 0.0, None, 99) == (order, None)
    engine = FakeEngine(LEGACY)
    decision = TradeDecision("TST", "buy", 6, 80.0, ["x"], 2.4)
    assert engine._etf_core_order_gate("TST", decision, order, AccountSnapshot(0, 0, 0), None) == (decision, order)


# 2. on: small-cap new buys blocked with a reason code
def test_small_cap_new_buy_blocked():
    data = bars(uptrend())
    decision = TechnicalStrategy(ON).decide("TST", data, None)
    assert decision.action == "hold" and decision.reasons == [SYMBOL_BLOCKED]
    gated, reason = buy_gate(ON, "TST", buy_order("TST"), 80.0, 1000.0, None, 0)
    assert gated is None and reason == SYMBOL_BLOCKED
    engine = FakeEngine(ON)
    dec, order = engine._etf_core_order_gate(
        "TST", TradeDecision("TST", "buy", 6, 80.0, ["sma_trend"]), buy_order("TST"),
        AccountSnapshot(1000, 1000, 1000), None)
    assert order is None and dec.action == "hold" and dec.reasons[-1] == SYMBOL_BLOCKED


def test_symbol_whitelist_is_configurable_and_normalised():
    assert core_symbols(replace(ON, etf_core_symbols=["spym", " qqqm "])) == frozenset({"SPYM", "QQQM"})
    assert core_symbols(replace(ON, etf_core_symbols="SPYM,QQQM")) == frozenset({"SPYM", "QQQM"})
    cfg = replace(ON, etf_core_symbols=("QQQM",))
    assert TechnicalStrategy(cfg).decide("SPYM", bars(uptrend(), "SPYM"), None).reasons == [SYMBOL_BLOCKED]
    assert TechnicalStrategy(cfg).decide("QQQM", bars(uptrend(), "QQQM"), None).reasons == [ENTRY]


# 3. whitelisted ETF: whole-share entry needs price * (1 + fee) in cash
def test_whitelisted_etf_entry_and_cash_guard():
    data = bars([80.0] * 30, "SPYM")  # no technical signal needed
    decision = TechnicalStrategy(ON).decide("SPYM", data, None)
    assert decision.action == "buy" and decision.reasons == [ENTRY]
    assert decision.risk_per_share == 80.0 * ON.etf_core_catastrophe_stop_pct
    assert affordable_whole_shares(ON, 80.0, 80.0 * 1.0045) == 1
    assert affordable_whole_shares(ON, 80.0, 80.35) == 0
    assert buy_gate(ON, "SPYM", buy_order(), 80.0, 80.35, None, 0) == (None, INSUFFICIENT_CASH)
    gated, reason = buy_gate(ON, "SPYM", buy_order(qty=1), 80.0, 80.36, None, 0)
    assert reason is None and gated.qty == 1.0 and gated.limit_price == 80.0
    # qty is clamped to affordable whole shares; notional orders become whole shares
    gated, _ = buy_gate(ON, "SPYM", buy_order(qty=5), 80.0, 170.0, None, 0)
    assert gated.qty == 2.0
    notional = OrderRequest(symbol="SPYM", side="buy", notional=130.0)
    gated, _ = buy_gate(ON, "SPYM", notional, 80.0, 135.0, None, 0)
    assert gated.qty == 1.0 and gated.notional is None and gated.type == "limit"
    assert buy_gate(ON, "SPYM", OrderRequest(symbol="SPYM", side="buy", notional=70.0), 80.0, 135.0, None, 0) \
        == (None, INSUFFICIENT_CASH)


def test_no_repeat_buy_while_held():
    held = Position("SPYM", 1, 81.0, 80.0, 81.0)
    decision = TechnicalStrategy(ON).decide("SPYM", bars(uptrend(), "SPYM"), held)
    assert decision.action == "hold" and decision.reasons == [HOLD]
    assert buy_gate(ON, "SPYM", buy_order(), 80.0, 1000.0, held, 0) == (None, ALREADY_HELD)


# 4. no churn on -3% / +5% / trailing / time stops for core ETFs
def test_core_etf_ignores_tight_stops_and_time_stop():
    data = bars(uptrend(), "SPYM")
    strat = TechnicalStrategy(ON)
    for price, high in ((96.9, 100.0), (95.0, 100.0), (105.5, 105.5), (103.0, 106.0)):
        pos = Position("SPYM", 1, price, 100.0, high)
        assert strat.protective_exit("SPYM", data, pos) is None
        assert strat.decide("SPYM", data, pos).reasons == [HOLD]
    # same prices under legacy config do rotate
    assert TechnicalStrategy(LEGACY).protective_exit("SPYM", data, Position("SPYM", 1, 105.5, 100.0, 105.5)).action == "sell"
    # catastrophe stop still protects the account
    crash = Position("SPYM", 1, 74.0, 100.0, 100.0)
    assert strat.decide("SPYM", data, crash).reasons == [CATASTROPHE_STOP]
    # session time-based sell / phase1 time stop do not rotate the core ETF
    settings = TradingSettings(time_based_sell_enabled=True, max_holding_minutes=10)
    engine = FakeEngine(replace(ON, phase1_guard_enabled=True), settings, held_minutes=10**7)
    hold = TradeDecision("SPYM", "hold", 0, 100.0, [HOLD])
    assert engine._time_based_sell_decision("SPYM", hold, Position("SPYM", 1, 100.0, 100.0)) == hold
    # hold flag off -> legacy tight exits back for the ETF
    flag_off = replace(ON, etf_core_hold_without_tight_stops=False)
    assert TechnicalStrategy(flag_off).protective_exit("SPYM", data, Position("SPYM", 1, 96.9, 100.0, 100.0)).reasons \
        == ["fixed_stop_loss"]


# 5. small caps held before the switch keep legacy exits (no panic sell)
def test_pre_existing_small_cap_uses_legacy_exits():
    data = bars(uptrend())
    strat = TechnicalStrategy(ON)
    calm = Position("TST", 1, data[-1].close, data[-1].close, data[-1].close)
    assert strat.decide("TST", data, calm) == TechnicalStrategy(LEGACY).decide("TST", data, calm)
    assert strat.decide("TST", data, calm).action != "sell"
    stop = Position("TST", 1, 96.9, 100.0, 100.0)
    assert strat.decide("TST", data, stop).reasons == ["fixed_stop_loss"]
    engine = FakeEngine(ON, TradingSettings(time_based_sell_enabled=True, max_holding_minutes=10), held_minutes=60)
    hold = TradeDecision("TST", "hold", 0, 100.0, ["no_signal"])
    assert engine._time_based_sell_decision("TST", hold, calm).reasons[-1] == "max_holding_minutes"
    # sells are never gated by the ETF core gate
    sell = OrderRequest(symbol="TST", side="sell", qty=1)
    assert buy_gate(ON, "TST", sell, 100.0, 0.0, calm, 99) == (sell, None)


# 6. monthly order cap
def test_monthly_order_cap(tmp_path):
    path = tmp_path / "etf_core_order_ledger.json"
    ledger = EtfCoreOrderLedger(path)
    engine = FakeEngine(ON, ledger=ledger)
    account = AccountSnapshot(500, 500, 500)
    decision = TradeDecision("SPYM", "buy", 5, 80.0, [ENTRY], 20.0)
    _, order = engine._etf_core_order_gate("SPYM", decision, buy_order(), account, None)
    assert order is not None
    engine._etf_core_record(order, {"status": "dry_run"})
    engine._etf_core_record(OrderRequest(symbol="SPYM", side="sell", qty=1), {"status": "dry_run"})
    engine._etf_core_record(OrderRequest(symbol="TST", side="sell", qty=1), {"status": "dry_run"})
    engine._etf_core_record(buy_order(), {"status": "blocked", "reason": "x"})
    assert ledger.count(NOW) == 2
    dec, order = engine._etf_core_order_gate("SPYM", decision, buy_order(), account, None)
    assert order is None and dec.reasons[-1] == MONTHLY_CAP
    # persisted across restarts, resets next month
    assert EtfCoreOrderLedger(path).count(NOW) == 2
    assert EtfCoreOrderLedger(path).count(datetime(2027, 1, 5, 15, tzinfo=timezone.utc)) == 0


def test_settings_switch_reaches_strategy_config():
    from nasdaq_auto_trader.config import AppConfig
    from nasdaq_auto_trader.config_runtime import apply_settings_to_app_config
    off = apply_settings_to_app_config(AppConfig(), TradingSettings())
    on = apply_settings_to_app_config(AppConfig(), TradingSettings(etf_core_mode_enabled=True))
    assert off.strategy.etf_core_mode_enabled is False
    assert on.strategy.etf_core_mode_enabled is True
    assert replace(on.strategy, etf_core_mode_enabled=False) == off.strategy


def test_no_rebuy_within_cooldown_after_core_sell(tmp_path):
    ledger = EtfCoreOrderLedger(tmp_path / "ledger.json")
    engine = FakeEngine(replace(ON, etf_core_max_orders_per_month=5), ledger=ledger)
    engine._etf_core_record(OrderRequest(symbol="SPYM", side="sell", qty=1), {"status": "dry_run"})
    decision = TradeDecision("SPYM", "buy", 5, 80.0, [ENTRY], 20.0)
    dec, order = engine._etf_core_order_gate("SPYM", decision, buy_order(), AccountSnapshot(500, 500, 500), None)
    assert order is None and dec.reasons[-1] == REENTRY_COOLDOWN
    reloaded = EtfCoreOrderLedger(tmp_path / "ledger.json")
    assert reloaded.days_since_sell(NOW) == 0
    assert buy_gate(ON, "SPYM", buy_order(), 80.0, 500.0, None, 0, 29.9) == (None, REENTRY_COOLDOWN)
    gated, reason = buy_gate(ON, "SPYM", buy_order(), 80.0, 500.0, None, 0, 30.0)
    assert reason is None and gated.qty == 1.0
