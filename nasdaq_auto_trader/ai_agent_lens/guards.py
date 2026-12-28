"""Hard kill-switches for the stage-1 paper/backtest runner.

The thresholds are code constants. A caller can choose a stricter daily-loss
or slippage cap and cannot loosen any of them. Tripping a switch is sticky for
the rest of the run: later entries stop, and the original event stays logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

from ..market_hours import EASTERN, regular_market_session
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


def stale_gap_seconds(previous: datetime, current: datetime, timeframe: str) -> float:
    """Return the seconds that count toward the stale-bar limit.

    Daily and slower timeframes use the wall clock. An intraday pair whose
    timestamps both sit on a regular NASDAQ session, including the opening
    and closing prints, counts only regular-session time. The scheduled
    close through the next open drops out, so overnights, weekends, and
    exchange holidays are not missing bars. Silence inside one session still
    counts in full, and a timestamp outside the session keeps the wall clock.
    """

    previous_utc = _aware_utc(previous)
    current_utc = _aware_utc(current)
    wall = (current_utc - previous_utc).total_seconds()
    if wall <= 0 or timeframe_seconds(timeframe) >= 86_400:
        return wall
    bounds = _session_bounds_between(
        previous_utc.astimezone(EASTERN).date().isoformat(),
        current_utc.astimezone(EASTERN).date().isoformat(),
    )
    on_session = _on_regular_session(previous_utc, bounds) and _on_regular_session(
        current_utc, bounds
    )
    if on_session:
        return _open_session_seconds(previous_utc, current_utc, bounds)
    return wall


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@lru_cache(maxsize=4096)
def _session_bounds_between(
    start_day: str,
    end_day: str,
) -> tuple[tuple[datetime, datetime], ...]:
    """Regular-session open/close instants for each calendar day in the span.

    ``regular_market_session`` is the source of the open and close. A probe
    at 12:00 Eastern still returns those instants on an early-close day, and
    returns blanks on weekends and holidays. The closing print is part of
    the session even though ``is_open`` is false at that exact instant.
    """

    first = date.fromisoformat(min(start_day, end_day))
    last = date.fromisoformat(max(start_day, end_day))
    bounds: list[tuple[datetime, datetime]] = []
    day = first
    while day <= last:
        probe = datetime(day.year, day.month, day.day, 12, 0, tzinfo=EASTERN)
        session = regular_market_session(probe)
        if session.opens_at and session.closes_at:
            bounds.append(
                (
                    datetime.fromisoformat(session.opens_at),
                    datetime.fromisoformat(session.closes_at),
                )
            )
        day += timedelta(days=1)
    return tuple(bounds)


def _on_regular_session(
    moment: datetime,
    bounds: tuple[tuple[datetime, datetime], ...],
) -> bool:
    eastern = moment.astimezone(EASTERN)
    return any(opens_at <= eastern <= closes_at for opens_at, closes_at in bounds)


def _open_session_seconds(
    previous: datetime,
    current: datetime,
    bounds: tuple[tuple[datetime, datetime], ...],
) -> float:
    start = previous.astimezone(EASTERN)
    end = current.astimezone(EASTERN)
    total = 0.0
    for opens_at, closes_at in bounds:
        lo = max(start, opens_at)
        hi = min(end, closes_at)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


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
        """Halt when consecutive closed bars leave more than the stale limit.

        Intraday close-to-next-open breaks are not gaps. A hole longer than
        1.5 bars inside one regular session still halts.
        """

        gap = stale_gap_seconds(previous, current, timeframe)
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
        """Halt when the newest closed bar is already stale relative to ``as_of``.

        The age uses the same session clock as ``observe_bar_gap``.
        """

        gap = stale_gap_seconds(last_bar_time, as_of, timeframe)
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
