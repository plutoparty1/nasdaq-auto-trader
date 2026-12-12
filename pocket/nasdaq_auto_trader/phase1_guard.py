"""Phase 1 loss-containment guard (opt-in, default off).

Adds entry filters and extra protective exits on top of the existing rules.
It never removes or loosens an existing stop, limit or gate:
- entries: benchmark regime (close above its long SMA), ATR move must cover a
  multiple of round-trip cost, recent single-day surge excluded, minimum
  market-open wait;
- exits: ATR stop from entry, ATR trailing stop from the high-water mark and a
  calendar holding limit. These only add sell signals.
Missing or invalid regime data blocks new entries (fail closed).
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from math import isfinite

from .indicators import atr, sma
from .models import Bar, Position
from .strategy_config import StrategyConfig

RegimeProvider = Callable[[], "bool | None"]


def benchmark_regime_ok(bars: Sequence[Bar], period: int) -> bool | None:
    """True when the last close is above its SMA; None when data is unusable."""
    closes = [bar.close for bar in bars]
    if period <= 0 or len(closes) < period or any(not isfinite(c) or c <= 0 for c in closes[-period:]):
        return None
    return closes[-1] > sma(closes, period)


def max_daily_gain(bars: Sequence[Bar], window: int) -> float | None:
    closes = [bar.close for bar in bars]
    if len(closes) < window + 1:
        return None
    tail = closes[-(window + 1):]
    return max(tail[i] / tail[i - 1] - 1 for i in range(1, len(tail)))


def entry_block_reason(config: StrategyConfig, bars: list[Bar], latest_price: float,
                       regime: RegimeProvider | None) -> str | None:
    """Return a hold reason when Phase 1 rejects a buy, else None."""
    if not config.phase1_guard_enabled:
        return None
    state = regime() if regime is not None else None
    if state is None:
        return "phase1_regime_unavailable"
    if not state:
        return "phase1_regime_off"
    if len(bars) < config.atr_period + 1 or not isfinite(latest_price) or latest_price <= 0:
        return "phase1_atr_unavailable"
    atr_value = atr(bars, config.atr_period)
    if not isfinite(atr_value) or atr_value <= 0:
        return "phase1_atr_unavailable"
    expected_move = config.phase1_atr_stop_multiplier * atr_value / latest_price
    if expected_move < config.phase1_min_move_cost_multiple * config.phase1_roundtrip_cost_pct:
        return "phase1_move_below_cost"
    surge = max_daily_gain(bars, config.phase1_surge_window)
    if surge is None:
        return "phase1_surge_unavailable"
    if surge > config.phase1_max_daily_surge_pct:
        return "phase1_recent_surge"
    return None


def exit_reason(config: StrategyConfig, bars: list[Bar], position: Position,
                latest_price: float) -> str | None:
    """Return an additional protective sell reason, else None."""
    if not config.phase1_guard_enabled or len(bars) < config.atr_period + 1:
        return None
    atr_value = atr(bars, config.atr_period)
    if not isfinite(atr_value) or atr_value <= 0:
        return None
    if latest_price <= position.avg_entry_price - config.phase1_atr_stop_multiplier * atr_value:
        return "phase1_atr_stop"
    high_water = position.high_water_price
    if (high_water is not None and isfinite(high_water)
            and latest_price <= high_water - config.phase1_atr_trail_multiplier * atr_value):
        return "phase1_atr_trailing_stop"
    return None


def time_stop_due(config: StrategyConfig, held_minutes: float | None) -> bool:
    return (config.phase1_guard_enabled and held_minutes is not None
            and config.phase1_max_holding_days > 0
            and held_minutes >= config.phase1_max_holding_days * 24 * 60)
