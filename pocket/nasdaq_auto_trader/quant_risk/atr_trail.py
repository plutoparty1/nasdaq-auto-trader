"""Causal chandelier / ATR trailing stop with a breakeven ratchet."""

from __future__ import annotations

from math import isfinite
from typing import Sequence

from nasdaq_auto_trader.indicators import IndicatorInputError, atr
from nasdaq_auto_trader.models import Bar, Position


DEFAULT_ATR_PERIOD = 14
DEFAULT_CHANDELIER_K = 3.0
BREAKEVEN_R = 1.0
LOCK_R = 1.5
LOCK_FRACTION = 0.5


def highest_close(bars: Sequence[Bar], fallback: float) -> float:
    closes = [bar.close for bar in bars if isfinite(bar.close) and bar.close > 0]
    if not closes:
        return fallback
    return max(closes)


def chandelier_stop(
    *,
    entry: float,
    highest_close_price: float,
    atr_value: float,
    initial_stop: float,
    k: float = DEFAULT_CHANDELIER_K,
    breakeven_r: float = BREAKEVEN_R,
    lock_r: float = LOCK_R,
    lock_fraction: float = LOCK_FRACTION,
) -> float:
    """Return the tighter of the initial stop, chandelier trail, and R ratchet.

    All inputs must be known at the decision bar. The trail never loosens a
    previously valid stop below ``initial_stop``.
    """

    values = (entry, highest_close_price, atr_value, initial_stop, k)
    if any(not isfinite(value) for value in values) or entry <= 0 or atr_value <= 0 or k <= 0:
        return initial_stop
    trail = highest_close_price - k * atr_value
    stop = max(initial_stop, trail)
    risk = entry - initial_stop
    if risk > 0 and highest_close_price >= entry + breakeven_r * risk:
        stop = max(stop, entry)
    if risk > 0 and highest_close_price >= entry + lock_r * risk:
        stop = max(stop, entry + lock_fraction * risk)
    return stop


def chandelier_stop_from_bars(
    bars: Sequence[Bar],
    position: Position,
    *,
    stop_loss_pct: float,
    atr_period: int = DEFAULT_ATR_PERIOD,
    k: float = DEFAULT_CHANDELIER_K,
) -> float | None:
    """Compute the causal chandelier stop from the supplied closed bars."""

    entry = position.avg_entry_price
    if not isfinite(entry) or entry <= 0 or not isfinite(stop_loss_pct) or stop_loss_pct <= 0:
        return None
    if len(bars) < atr_period + 1:
        return None
    try:
        atr_value = atr(list(bars), atr_period)
    except IndicatorInputError:
        return None
    # Prefer the tracked high-water mark so a long lookback cannot trail from a
    # pre-entry high. Fall back to the latest close versus entry.
    if position.high_water_price is not None and isfinite(position.high_water_price) and position.high_water_price > 0:
        high_close = max(position.high_water_price, entry)
    else:
        high_close = max(entry, bars[-1].close if bars else entry)
    initial_stop = entry * (1.0 - stop_loss_pct)
    return chandelier_stop(
        entry=entry,
        highest_close_price=high_close,
        atr_value=atr_value,
        initial_stop=initial_stop,
        k=k,
    )


def chandelier_exit_hit(latest_price: float, stop: float | None) -> bool:
    return (
        stop is not None
        and isfinite(latest_price)
        and isfinite(stop)
        and latest_price > 0
        and latest_price <= stop
    )
