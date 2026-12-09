"""Stable planned risk anchored to the always-active fixed protective stop.

ATR is recalculated on later bars. A temporarily tighter ATR cannot justify
sizing below the fixed distance unless the entry ATR stop is retained.
This models software stop thresholds, not a guaranteed execution price.
Fees, tax and slippage are added separately by the budget risk manager.
"""
from math import isfinite

from .models import Bar
from .strategy_config import StrategyConfig


def planned_stop_distance(config: StrategyConfig, bars: list[Bar], entry_price: float) -> float | None:
    if (not isfinite(entry_price) or entry_price <= 0
            or not isfinite(config.stop_loss_pct) or not 0 < config.stop_loss_pct < 1):
        return None
    return entry_price * config.stop_loss_pct
