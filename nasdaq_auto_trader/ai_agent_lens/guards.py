"""Hard kill-switches for the stage-1 paper/backtest runner.

The thresholds are code constants. A caller can choose a stricter daily-loss
or slippage cap and cannot loosen any of them. Tripping a switch is sticky for
the rest of the run: later entries stop, and the original event stays logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .clock import timeframe_seconds


HARD_DAILY_LOSS_LIMIT_PCT = 2.0
HARD_CONSECUTIVE_LOSSES = 3
HARD_MAX_SLIPPAGE_PCT = 0.5
HARD_STALE_GAP_MULTIPLE = 1.5
HARD_DAILY_STALE_SECONDS = 5 * 86_400


class KillSwitchConfigError(ValueError):
    """Raised when a caller tries to loosen a hard kill-switch."""


@dataclass(frozen=True, slots=True)
class HaltEvent:
    """One explicit halt. ``code`` is stable for journals and tests."""

    code: str
    detail: str
    timestamp: str | None


def stale_limit_seconds(timeframe: str) -> float:
    """Return the hard gap, in seconds, after which a bar is stale."""

    nominal = timeframe_seconds(timeframe)
    if nominal >= 86_400:
        return float(HARD_DAILY_STALE_SECONDS)
    return nominal * HARD_STALE_GAP_MULTIPLE


class KillSwitchMonitor:
    """Watch equity, losses, slippage and data age. Halt entries when any trip."""

    def __init__(
        self,
        daily_loss_limit_pct: float = HARD_DAILY_LOSS_LIMIT_PCT,
        max_slippage_pct: float = HARD_MAX_SLIPPAGE_PCT,
    ) -> None:
        if daily_loss_limit_pct > HARD_DAILY_LOSS_LIMIT_PCT:
            raise KillSwitchConfigError(
                "daily loss limit cannot be loosened above 2%"
            )
        if max_slippage_pct > HARD_MAX_SLIPPAGE_PCT:
            raise KillSwitchConfigError(
                "slippage cap cannot be loosened above 0.5%"
            )
        if daily_loss_limit_pct <= 0 or max_slippage_pct <= 0:
            raise KillSwitchConfigError("kill-switch caps must be positive")
        self.daily_loss_limit_pct = daily_loss_limit_pct
        self.max_slippage_pct = max_slippage_pct
        self.halted = False
        self.events: list[HaltEvent] = []
        self.consecutive_losses = 0
        self._day: str | None = None
        self._day_start_equity: float | None = None

    def observe_equity(
        self,
        day: str,
        equity: float,
        timestamp: str | None,
    ) -> HaltEvent | None:
        """Set the session baseline, then halt at a loss of at least 2%."""

        if self._day != day or self._day_start_equity is None:
            self._day = day
            self._day_start_equity = equity
            return None
        if self._day_start_equity <= 0:
            return self._trip(
                "daily_loss_limit",
                "day-start equity is not positive",
                timestamp,
            )
        if (self._day_start_equity - equity) * 100.0 >= (
            self._day_start_equity * self.daily_loss_limit_pct
        ):
            loss_pct = (self._day_start_equity - equity) / self._day_start_equity * 100.0
            return self._trip(
                "daily_loss_limit",
                (
                    f"session loss {loss_pct:.4f}% >= "
                    f"{self.daily_loss_limit_pct:.4f}%"
                ),
                timestamp,
            )
        return None

    def observe_closed_trade(self, pnl: float, timestamp: str | None) -> HaltEvent | None:
        """Halt on the third consecutive losing round trip. A win resets the streak."""

        if pnl < 0:
            self.consecutive_losses += 1
        elif pnl > 0:
            self.consecutive_losses = 0
        if self.consecutive_losses >= HARD_CONSECUTIVE_LOSSES:
            return self._trip(
                "consecutive_losses",
                f"{self.consecutive_losses} consecutive losing trades",
                timestamp,
            )
        return None

    def observe_slippage(self, slippage_pct: float, timestamp: str | None) -> HaltEvent | None:
        """Halt when simulated or observed slippage is greater than 0.5%."""

        if slippage_pct > self.max_slippage_pct:
            return self._trip(
                "slippage",
                f"slippage {slippage_pct:.4f}% > {self.max_slippage_pct:.4f}%",
                timestamp,
            )
        return None

    def observe_bar_gap(
        self,
        previous: datetime,
        current: datetime,
        timeframe: str,
        timestamp: str | None,
    ) -> HaltEvent | None:
        """Halt when consecutive closed bars are too far apart."""

        gap = (current - previous).total_seconds()
        limit = stale_limit_seconds(timeframe)
        if gap > limit:
            return self._trip(
                "stale_market_data",
                f"bar gap {gap:.0f}s exceeds stale limit {limit:.0f}s",
                timestamp,
            )
        return None

    def observe_as_of(
        self,
        last_bar_time: datetime,
        as_of: datetime,
        timeframe: str,
        timestamp: str | None,
    ) -> HaltEvent | None:
        """Halt when the newest closed bar is already stale relative to ``as_of``."""

        gap = (as_of - last_bar_time).total_seconds()
        limit = stale_limit_seconds(timeframe)
        if gap > limit:
            return self._trip(
                "stale_market_data",
                f"last bar is {gap:.0f}s behind as_of; stale limit is {limit:.0f}s",
                timestamp,
            )
        return None

    def _trip(self, code: str, detail: str, timestamp: str | None) -> HaltEvent | None:
        self.halted = True
        if any(event.code == code for event in self.events):
            return None
        event = HaltEvent(code=code, detail=detail, timestamp=timestamp)
        self.events.append(event)
        return event
