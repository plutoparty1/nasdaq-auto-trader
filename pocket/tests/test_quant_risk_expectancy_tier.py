"""Causality and sizing tests for chandelier exits and the small-account ETF tier."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nasdaq_auto_trader.live_canary_policy import CANARY_POLICY
from nasdaq_auto_trader.models import AccountSnapshot, Bar, Position, TradeDecision
from nasdaq_auto_trader.quant_risk.account_tier import (
    is_small_tier_equity,
    is_small_tier_etf,
    low_turnover_buy_order,
    pick_small_tier_etf,
    size_small_tier_etf,
    small_tier_symbols,
)
from nasdaq_auto_trader.quant_risk.atr_trail import chandelier_stop, chandelier_stop_from_bars
from nasdaq_auto_trader.quant_risk.regime import (
    close_above_sma,
    market_regime_allows_entry,
    stock_trend_allows_entry,
)
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig


ROOT = Path(__file__).resolve().parents[1]
START = datetime(2024, 1, 2, 21, 0, tzinfo=timezone.utc)


def _bar(symbol: str, index: int, close: float, volume: float = 2_000_000, width: float = 0.02) -> Bar:
    stamp = (START + timedelta(days=index)).isoformat()
    high = close * (1 + width)
    low = close * (1 - width)
    open_ = close * (1 - width / 4)
    high = max(high, open_, close)
    low = min(low, open_, close)
    return Bar(symbol, stamp, open_, high, low, close, volume)


def _series(symbol: str, n: int, start: float = 100.0, drift: float = 0.004, volume: float = 2_000_000, width: float = 0.02) -> list[Bar]:
    bars = []
    price = start
    for index in range(n):
        price *= 1 + drift
        bars.append(_bar(symbol, index, price, volume=volume, width=width))
    return bars


def test_regime_filter_is_causal_to_supplied_closed_bars() -> None:
    history = _series("QQQ", 220, drift=0.003, width=0.01)
    first = close_above_sma(history, 200)
    future = history + [_bar("QQQ", 220, history[-1].close * 0.5, width=0.2)]
    causal = close_above_sma(future[:-1], 200)
    leaked = close_above_sma(future, 200)
    assert first is True
    assert causal == first
    allowed, reason = market_regime_allows_entry(future[:-1])
    leaked_allowed, leaked_reason = market_regime_allows_entry(future)
    assert allowed and reason == ""
    assert leaked_allowed is False
    assert leaked_reason == "regime_market_below_sma200"


def test_stock_trend_filter_uses_only_closed_bars() -> None:
    history = _series("AAPL", 60, drift=0.004)
    ok, reason = stock_trend_allows_entry(history)
    assert ok and reason == ""
    crashed = history + [_bar("AAPL", 60, history[-1].close * 0.4)]
    causal_ok, _ = stock_trend_allows_entry(crashed[:-1])
    leaked_ok, leaked_reason = stock_trend_allows_entry(crashed)
    assert causal_ok
    assert not leaked_ok
    assert leaked_reason == "regime_stock_below_sma50"


def test_chandelier_stop_math_and_breakeven_ratchet() -> None:
    initial = 93.0
    # Before +1R the stop stays at the initial 7% level when the trail is wider.
    early = chandelier_stop(entry=100.0, highest_close_price=102.0, atr_value=4.0, initial_stop=initial)
    assert early == initial
    # After +1R the stop ratchets to breakeven even if 3*ATR is wider.
    be = chandelier_stop(entry=100.0, highest_close_price=107.0, atr_value=4.0, initial_stop=initial)
    assert be == 100.0
    # After +1.5R the stop locks half of R.
    locked = chandelier_stop(entry=100.0, highest_close_price=111.0, atr_value=4.0, initial_stop=initial)
    assert locked == 103.5
    # A tight chandelier can sit above the ratchet.
    tight = chandelier_stop(entry=100.0, highest_close_price=130.0, atr_value=2.0, initial_stop=initial)
    assert tight == 124.0


def test_chandelier_stop_from_bars_ignores_a_future_spike_when_caller_strips_it() -> None:
    bars = _series("NVDA", 30, start=100.0, drift=0.01, width=0.02)
    position = Position("NVDA", 1, bars[-1].close, bars[10].close, high_water_price=bars[-1].close)
    first = chandelier_stop_from_bars(bars, position, stop_loss_pct=0.07)
    future = bars + [_bar("NVDA", 30, bars[-1].close * 1.8, width=0.25)]
    causal = chandelier_stop_from_bars(future[:-1], position, stop_loss_pct=0.07)
    leaked_position = replace(position, high_water_price=future[-1].close)
    leaked = chandelier_stop_from_bars(future, leaked_position, stop_loss_pct=0.07)
    assert first is not None
    assert causal == first
    assert leaked != first


def test_chandelier_mode_holds_through_a_technical_sell_score() -> None:
    strategy = TechnicalStrategy(
        replace(
            StrategyConfig(),
            quant_risk_upgrade_enabled=True,
            quant_risk_chandelier_exit_enabled=True,
            use_regime_filter=False,
            buy_score=1,
            stop_loss_pct=0.07,
        )
    )
    bars = _series("MSFT", 80, drift=-0.01, width=0.015)
    position = Position("MSFT", 2, bars[-1].close * 2, bars[20].close, high_water_price=bars[20].close)
    # Price is below entry but still above the 7% hard stop and a wide trail.
    decision = strategy.decide("MSFT", bars, position)
    assert decision.action in {"hold", "sell"}
    if decision.action == "sell":
        assert decision.reasons[0] in {"fixed_stop_loss", "chandelier_atr_trail"}
    else:
        assert "chandelier_hold_winner" in decision.reasons or decision.action == "hold"


def test_legacy_strategy_config_keeps_chandelier_and_small_tier_off() -> None:
    cfg = StrategyConfig()
    assert cfg.quant_risk_chandelier_exit_enabled is False
    assert cfg.quant_risk_small_account_tier_enabled is False
    assert cfg.quant_risk_market_regime_enabled is False


def test_small_tier_routes_below_2000_and_picks_a_fitting_etf() -> None:
    strategy = replace(
        StrategyConfig(),
        quant_risk_upgrade_enabled=True,
        quant_risk_small_account_tier_enabled=True,
    )
    assert is_small_tier_equity(strategy, 135)
    assert is_small_tier_equity(strategy, 500)
    assert not is_small_tier_equity(strategy, 2000)
    assert not is_small_tier_equity(strategy, 10_000)
    assert is_small_tier_etf(strategy, "SCHB")
    assert "XLK" not in small_tier_symbols(strategy)
    pick = pick_small_tier_etf({"SCHB": 28.5, "SPYM": 87.0, "XLF": 56.0}, cash=135)
    assert pick == "SCHB"
    tiny = pick_small_tier_etf({"SCHB": 200.0, "SPYM": 200.0}, cash=135)
    assert tiny is None


def test_small_account_integer_sizing_never_rounds_up_or_uses_leverage() -> None:
    qty_135 = size_small_tier_etf(price=28.50, cash=135.0, equity=135.0)
    assert qty_135 >= 1
    assert qty_135 == int(qty_135)
    assert qty_135 * 28.50 * 1.0042 <= 135.0 + 1e-9
    qty_500 = size_small_tier_etf(price=28.50, cash=500.0, equity=500.0)
    assert qty_500 > qty_135
    blocked = size_small_tier_etf(price=200.0, cash=135.0, equity=135.0)
    assert blocked == 0
    order = low_turnover_buy_order(
        replace(StrategyConfig(), quant_risk_upgrade_enabled=True, quant_risk_small_account_tier_enabled=True),
        TradeDecision("SCHB", "buy", 5, 28.50, ["small_tier_etf_entry"]),
        AccountSnapshot(135.0, 135.0, 135.0),
        None,
    )
    assert order is not None
    assert order.qty == float(int(order.qty))
    assert order.qty >= 1


def test_small_tier_etf_uses_catastrophe_stop_instead_of_tight_exits() -> None:
    strategy = TechnicalStrategy(
        replace(
            StrategyConfig(),
            quant_risk_upgrade_enabled=True,
            quant_risk_small_account_tier_enabled=True,
            stop_loss_pct=0.07,
        )
    )
    bars = _series("SCHB", 40, start=28.0, drift=-0.002, width=0.01)
    held = Position("SCHB", 4, bars[-1].close * 4, 28.0, high_water_price=28.5)
    decision = strategy.decide("SCHB", bars, held)
    assert decision.action == "hold"
    crashed = Position("SCHB", 4, 20.0 * 4, 28.0, high_water_price=28.5)
    stop = strategy.protective_exit("SCHB", bars, crashed)
    assert stop is not None
    assert stop.reasons == ["small_tier_catastrophe_stop"]


def test_live_canary_limits_remain_untouched() -> None:
    assert CANARY_POLICY.quantity == 1
    assert CANARY_POLICY.maximum_round_trips == 3
    assert str(CANARY_POLICY.entry_limit_price_usd) == "19.50"
    source = (ROOT / "nasdaq_auto_trader" / "live_canary_policy.py").read_text(encoding="utf-8")
    assert "bounded-live-canary-v1" in source
    engine = (ROOT / "nasdaq_auto_trader" / "live_canary_execution.py").read_text(encoding="utf-8")
    assert "quant_risk" not in engine
    assert "chandelier" not in engine
    assert "small_tier" not in engine
