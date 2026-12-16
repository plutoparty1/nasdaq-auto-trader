"""Profit-exit distances. The fixed stop is never moved.

When winners-run is on, a profit exit cannot be closer than the stop, and the
trailing stop does not arm until a full give-back still leaves that minimum.
The stored take-profit and trailing rates stay as the operator entered them.
Entry screens keep using those stored rates.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .strategy_config import StrategyConfig


@dataclass(frozen=True, slots=True)
class ProfitExitLevels:
    take_profit_pct: float
    trailing_activation_pct: float
    trailing_pct: float
    winners_run_applied: bool


def profit_exit_levels(config: StrategyConfig) -> ProfitExitLevels:
    """Return the profit thresholds the protective exit actually uses."""

    take = config.take_profit_pct
    activation = config.trailing_stop_activation_pct
    trail = config.trailing_stop_pct
    stored = ProfitExitLevels(take, activation, trail, False)
    if not config.winners_run_enabled:
        return stored
    stop = config.stop_loss_pct
    multiples = (config.min_reward_r, config.trail_arm_r, config.take_profit_r)
    if (not _fraction(stop) or not _rate(take) or not _rate(activation) or not _rate(trail)
            or any(not _rate(value) for value in multiples)):
        return stored
    lock = stop * config.min_reward_r
    target = max(take, stop * config.take_profit_r, lock)
    if config.trailing_stop_enabled and activation > 0 and 0 < trail < 1:
        arm = max(activation, stop * config.trail_arm_r, (1 + lock) / (1 - trail) - 1)
    else:
        arm = activation
    return ProfitExitLevels(target, arm, trail, True)


def _fraction(value: float) -> bool:
    return _rate(value) and 0 < value < 1


def _rate(value: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0
