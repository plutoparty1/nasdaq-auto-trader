"""Causal market and single-name trend filters. Closed bars only."""

from __future__ import annotations

from math import isfinite
from typing import Sequence

from nasdaq_auto_trader.indicators import IndicatorInputError, sma
from nasdaq_auto_trader.models import Bar


REASON_SHORT = "regime_history_short"
REASON_INVALID = "regime_bars_invalid"
REASON_MARKET_OFF = "regime_market_below_sma200"
REASON_CROSS_OFF = "regime_sma50_not_above_sma200"
REASON_STOCK_OFF = "regime_stock_below_sma50"


def _closes(bars: Sequence[Bar]) -> list[float] | None:
    closes = [bar.close for bar in bars]
    if any(not isfinite(value) or value <= 0 for value in closes):
        return None
    return closes


def close_above_sma(bars: Sequence[Bar], period: int) -> bool | None:
    """True when the last supplied close is above its SMA. None if unusable."""

    closes = _closes(bars)
    if closes is None:
        return None
    if period <= 0 or len(closes) < period:
        return None
    try:
        average = sma(closes, period)
    except IndicatorInputError:
        return None
    if not isfinite(average) or average <= 0:
        return None
    return closes[-1] > average


def sma_fast_above_slow(bars: Sequence[Bar], fast: int, slow: int) -> bool | None:
    closes = _closes(bars)
    if closes is None or fast <= 0 or slow <= 0 or fast >= slow or len(closes) < slow:
        return None
    try:
        return sma(closes, fast) > sma(closes, slow)
    except IndicatorInputError:
        return None


def market_regime_allows_entry(
    bars: Sequence[Bar],
    *,
    require_close_above_sma200: bool = True,
    require_sma50_above_sma200: bool = False,
    sma_period: int = 200,
) -> tuple[bool, str]:
    """Reject-only benchmark filter. Caller must pass bars through t-1."""

    if require_close_above_sma200:
        state = close_above_sma(bars, sma_period)
        if state is None:
            return False, REASON_SHORT if len(bars) < sma_period else REASON_INVALID
        if not state:
            return False, REASON_MARKET_OFF
    if require_sma50_above_sma200:
        state = sma_fast_above_slow(bars, 50, sma_period)
        if state is None:
            return False, REASON_SHORT if len(bars) < sma_period else REASON_INVALID
        if not state:
            return False, REASON_CROSS_OFF
    return True, ""


def stock_trend_allows_entry(bars: Sequence[Bar], *, sma_period: int = 50) -> tuple[bool, str]:
    state = close_above_sma(bars, sma_period)
    if state is None:
        return False, REASON_SHORT if len(bars) < sma_period else REASON_INVALID
    if not state:
        return False, REASON_STOCK_OFF
    return True, ""
