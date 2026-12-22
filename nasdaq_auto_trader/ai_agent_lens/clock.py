"""Bar-time helpers for the closed-bar AI Agent Lens port.

Timestamps are treated as bar close times. The daily-loss session date is the
US/Eastern calendar date. Higher-timeframe buckets stay on UTC. TradingView-style
numeric timeframes are minutes (``60`` is one hour, ``240`` is four hours).
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..market_hours import EASTERN


def timeframe_seconds(timeframe: str) -> int:
    """Return the nominal length of a TradingView-style timeframe."""

    text = timeframe.strip().upper()
    aliases = {
        "D": 86_400,
        "1D": 86_400,
        "W": 7 * 86_400,
        "1W": 7 * 86_400,
    }
    if text in aliases:
        return aliases[text]
    if text.endswith("H") and text[:-1].isdigit():
        hours = int(text[:-1])
        if hours <= 0:
            raise ValueError(f"unsupported timeframe: {timeframe}")
        return hours * 3_600
    if text.isdigit():
        minutes = int(text)
        if minutes <= 0:
            raise ValueError(f"unsupported timeframe: {timeframe}")
        return minutes * 60
    raise ValueError(f"unsupported timeframe: {timeframe}")


def parse_bar_time(value: str) -> datetime:
    """Parse a bar close time and return an aware UTC datetime."""

    text = value.strip()
    if not text:
        raise ValueError("timestamp must not be blank")
    if len(text) == 8 and text.isdigit():
        parsed = datetime.strptime(text, "%Y%m%d").replace(tzinfo=timezone.utc)
        return parsed
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"timestamp must be ISO 8601: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_bar_time(value: datetime) -> str:
    """Format a bar close time the way the Pine packet does."""

    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def eastern_session_date(value: datetime) -> str:
    """Return the US/Eastern calendar date that keys the daily-loss limit.

    Regular-session prints share one New York date. The UTC date rolls over
    in the evening (20:00 EDT is already the next UTC day) and would open a
    fresh loss budget in the middle of that same Eastern day.
    """

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(EASTERN).date().isoformat()
