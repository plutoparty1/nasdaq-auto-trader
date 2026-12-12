from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from nasdaq_auto_trader.config_runtime import _market_time_buy_block
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.models import Bar, Position
from nasdaq_auto_trader.phase1_guard import (
    benchmark_regime_ok, entry_block_reason, exit_reason, max_daily_gain, time_stop_due,
)
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig

ON = replace(StrategyConfig(), phase1_guard_enabled=True)


def bars(closes, spread=0.04, symbol="TST"):
    return [Bar(symbol, f"2026-01-{i:03d}", c, c * (1 + spread / 2), c * (1 - spread / 2), c, 1_000_000)
            for i, c in enumerate(closes)]


def uptrend(n=260, start=10.0, step=0.004):
    return [start * (1 + step) ** i for i in range(n)]


def test_defaults_are_off_and_legacy_decision_unchanged():
    assert StrategyConfig().phase1_guard_enabled is False
    data = bars(uptrend())
    legacy = TechnicalStrategy().decide("TST", data, None)
    with_regime = TechnicalStrategy(market_regime=lambda: False).decide("TST", data, None)
    assert legacy == with_regime


def test_regime_helper_and_fail_closed():
    assert benchmark_regime_ok(bars(uptrend(210)), 200) is True
    assert benchmark_regime_ok(bars(list(reversed(uptrend(210)))), 200) is False
    assert benchmark_regime_ok(bars(uptrend(50)), 200) is None
    data = bars(uptrend())
    assert entry_block_reason(ON, data, data[-1].close, None) == "phase1_regime_unavailable"
    assert entry_block_reason(ON, data, data[-1].close, lambda: None) == "phase1_regime_unavailable"
    assert entry_block_reason(ON, data, data[-1].close, lambda: False) == "phase1_regime_off"


def test_buy_blocked_when_regime_off_and_allowed_when_on():
    data = bars(uptrend())
    base = TechnicalStrategy(StrategyConfig()).decide("TST", data, None)
    assert base.action == "buy"
    off = TechnicalStrategy(ON, market_regime=lambda: False).decide("TST", data, None)
    assert off.action == "hold" and "phase1_regime_off" in off.reasons
    on = TechnicalStrategy(ON, market_regime=lambda: True).decide("TST", data, None)
    assert on.action == "buy"


def test_low_volatility_and_surge_blocked():
    quiet = bars(uptrend(), spread=0.004)
    assert entry_block_reason(ON, quiet, quiet[-1].close, lambda: True) == "phase1_move_below_cost"
    closes = uptrend()
    closes[-3] = closes[-4] * 1.2
    for i in range(-2, 0):
        closes[i] = closes[i - 1] * 1.004
    jumpy = bars(closes)
    assert max_daily_gain(jumpy, 20) > 0.15
    assert entry_block_reason(ON, jumpy, jumpy[-1].close, lambda: True) == "phase1_recent_surge"


def test_atr_exits_only_add_sells():
    data = bars([10.0] * 30, spread=0.04)  # ATR ~ 0.4
    held = Position("TST", 1, 9.15, 10.0, 10.0)
    assert exit_reason(ON, data, held, 9.15) == "phase1_atr_stop"
    assert exit_reason(ON, data, held, 9.5) is None
    trail = Position("TST", 1, 11.5, 10.0, 12.8)
    assert exit_reason(ON, data, trail, 11.5) == "phase1_atr_trailing_stop"
    assert exit_reason(StrategyConfig(), data, held, 9.15) is None
    # the legacy fixed stop still fires first and is never loosened
    cfg = replace(ON, stop_loss_pct=0.03, trailing_stop_enabled=False, atr_stop_multiplier=0)
    decision = TechnicalStrategy(cfg, market_regime=lambda: True).decide(
        "TST", data, Position("TST", 1, 9.69, 10.0, 10.0))
    assert decision.action == "sell" and decision.reasons == ["fixed_stop_loss"]


def test_time_stop_threshold():
    assert time_stop_due(ON, 28 * 24 * 60) is True
    assert time_stop_due(ON, 27 * 24 * 60) is False
    assert time_stop_due(ON, None) is False
    assert time_stop_due(StrategyConfig(), 10**9) is False


def test_open_wait_only_tightens():
    now = datetime(2026, 12, 10, 14, 50, tzinfo=timezone.utc)  # 09:50 ET, 20 min after open
    assert _market_time_buy_block(TradingSettings(), now) is None
    assert _market_time_buy_block(TradingSettings(phase1_guard_enabled=True), now) == "market_open_wait_active"
    assert _market_time_buy_block(TradingSettings(market_open_wait_minutes=45), now) == "market_open_wait_active"
    later = datetime(2026, 12, 10, 15, 5, tzinfo=timezone.utc)
    assert _market_time_buy_block(TradingSettings(phase1_guard_enabled=True), later) is None
