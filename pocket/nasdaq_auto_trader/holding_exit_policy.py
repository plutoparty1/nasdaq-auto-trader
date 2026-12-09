"""Reviewed exit policy and strict, timestamped KIS quote parsing.

REST dymd/dhms are KIS display time (Asia/Seoul); websocket xymd/xhms
are exchange time. A response receipt time is never a quote timestamp.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class HoldingExitPolicy:
    normal_confirmation_sessions: int = 2
    atr_stop_floor_pct: float = 0.01
    atr_take_profit_floor_pct: float = 0.02
    quote_max_age_seconds: float = 60
    quote_future_tolerance_seconds: float = 5
    max_spread_pct: float = 0.02


EXIT_POLICY = HoldingExitPolicy()


class ExitQuoteError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExitQuote:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime
    received_at: datetime
    source: str = "kis_best_bid"


def parse_exit_quote(symbol: str, payload: dict, now: datetime,
                     policy: HoldingExitPolicy = EXIT_POLICY) -> ExitQuote:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ExitQuoteError("exit_quote_clock_timezone_required")
    actual = payload.get("code") or payload.get("symb")
    if not actual or str(actual).upper() != symbol.upper():
        raise ExitQuoteError("exit_quote_symbol_mismatch")
    def number(*keys):
        for key in keys:
            if key in payload:
                value = payload[key]
                if isinstance(value, bool):
                    break
                try:
                    result = float(str(value).replace(",", ""))
                except (TypeError, ValueError):
                    break
                if isfinite(result) and result > 0:
                    return result
                break
        raise ExitQuoteError("exit_quote_price_invalid")
    bid, ask = number("pbid1", "bid", "bp"), number("pask1", "ask", "ap")
    if ask < bid:
        raise ExitQuoteError("exit_quote_crossed")
    if (ask - bid) / ((ask + bid) / 2) > policy.max_spread_pct:
        raise ExitQuoteError("exit_quote_spread_too_wide")
    stamp = None
    # Prefer the timestamp belonging to the actual KIS quote, not a caller's
    # synthetic fetch time. Never fall back after an invalid present field.
    for date_key, time_key, zone in (
        ("dymd", "dhms", "Asia/Seoul"),
        ("kymd", "khms", "Asia/Seoul"),
        ("xymd", "xhms", "America/New_York"),
    ):
        if date_key in payload or time_key in payload:
            try:
                raw_date, raw_time = str(payload[date_key]), str(payload[time_key])
                if len(raw_date) != 8 or len(raw_time) != 6:
                    raise ValueError("timestamp width")
                stamp = datetime.strptime(raw_date + raw_time, "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo(zone))
            except (KeyError, TypeError, ValueError) as exc:
                raise ExitQuoteError("exit_quote_timestamp_invalid") from exc
            break
    if stamp is None:
        raise ExitQuoteError("exit_quote_timestamp_missing")
    age = (now - stamp).total_seconds()
    if age > policy.quote_max_age_seconds:
        raise ExitQuoteError("exit_quote_stale")
    if age < -policy.quote_future_tolerance_seconds:
        raise ExitQuoteError("exit_quote_future")
    return ExitQuote(symbol, bid, ask, stamp.astimezone(timezone.utc), now)
