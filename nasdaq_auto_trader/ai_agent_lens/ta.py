"""TradingView-compatible indicators for AI Agent Lens.

The formulas follow Pine ``ta.*`` as used by ``ai-agent-lens.pine``
(blob ``cd5a2b56b93e2e79107606269587d79fa4c96341``):

- ``ta.ema`` is recursive from the first value (``alpha = 2 / (length + 1)``).
  It is not seeded with an SMA. That differs from
  ``nasdaq_auto_trader.indicators.ema`` on purpose.
- ``ta.rma`` is Wilder smoothing seeded with the SMA of the first full window.
- ``ta.rsi``, ``ta.atr`` and ``ta.dmi`` are the standard Pine compositions of
  those primitives. ``ta.dmi`` forward-fills with the Pine ``fixnan`` behavior.
- ``ta.percentrank`` is the share of the previous ``length`` values that are
  less than or equal to the current value, times 100. The current bar is not
  part of that window.
"""

from __future__ import annotations


def ema(values: list[float], length: int) -> list[float]:
    """Return the Pine ``ta.ema`` series."""

    _require_length(length)
    if not values:
        return []
    alpha = 2.0 / (length + 1.0)
    previous = values[0]
    output = [previous]
    for value in values[1:]:
        previous = alpha * value + (1.0 - alpha) * previous
        output.append(previous)
    return output


def rma(values: list[float | None], length: int) -> list[float | None]:
    """Return the Pine ``ta.rma`` series, preserving leading missing values."""

    _require_length(length)
    alpha = 1.0 / length
    output: list[float | None] = []
    previous: float | None = None
    for index, value in enumerate(values):
        if previous is None:
            start = index - length + 1
            if start >= 0 and _window_ready(values, start, index + 1):
                window = values[start : index + 1]
                previous = sum(item for item in window if item is not None) / length
                output.append(previous)
                continue
            output.append(None)
            continue
        if value is None:
            previous = None
            output.append(None)
            continue
        previous = alpha * value + (1.0 - alpha) * previous
        output.append(previous)
    return output


def sma(values: list[float | None], length: int) -> list[float | None]:
    """Return the Pine ``ta.sma`` series. A missing input makes that window missing."""

    _require_length(length)
    output: list[float | None] = []
    for index in range(len(values)):
        start = index - length + 1
        if start < 0 or not _window_ready(values, start, index + 1):
            output.append(None)
            continue
        window = values[start : index + 1]
        output.append(sum(item for item in window if item is not None) / length)
    return output


def rsi(closes: list[float], length: int = 14) -> list[float | None]:
    """Return Pine ``ta.rsi`` using Wilder smoothing of up and down closes."""

    changes: list[float | None] = [None]
    for index in range(1, len(closes)):
        changes.append(closes[index] - closes[index - 1])
    gains = [None if change is None else max(change, 0.0) for change in changes]
    losses = [None if change is None else max(-change, 0.0) for change in changes]
    average_gain = rma(gains, length)
    average_loss = rma(losses, length)
    output: list[float | None] = []
    for gain, loss in zip(average_gain, average_loss):
        if gain is None or loss is None:
            output.append(None)
        elif loss == 0:
            output.append(100.0)
        elif gain == 0:
            output.append(0.0)
        else:
            relative = gain / loss
            output.append(100.0 - (100.0 / (1.0 + relative)))
    return output


def macd_histogram(
    closes: list[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> list[float]:
    """Return the Pine MACD histogram (MACD line minus signal line)."""

    if fast >= slow:
        raise ValueError("fast MACD length must be shorter than the slow length")
    fast_ema = ema(closes, fast)
    slow_ema = ema(closes, slow)
    line = [fast_value - slow_value for fast_value, slow_value in zip(fast_ema, slow_ema)]
    signal_line = ema(line, signal)
    return [macd_value - signal_value for macd_value, signal_value in zip(line, signal_line)]


def true_ranges(
    highs: list[float],
    lows: list[float],
    closes: list[float],
) -> list[float]:
    """Return Pine true range. The first bar is high minus low."""

    output: list[float] = []
    for index, (high, low) in enumerate(zip(highs, lows)):
        if index == 0:
            output.append(high - low)
            continue
        previous_close = closes[index - 1]
        output.append(
            max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
    return output


def atr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    length: int = 14,
) -> list[float | None]:
    """Return Pine ``ta.atr`` (RMA of true range)."""

    return rma(true_ranges(highs, lows, closes), length)


def dmi(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    length: int = 14,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Return Pine ``ta.dmi(length, length)`` as DI+, DI- and ADX."""

    plus_dm: list[float | None] = [None]
    minus_dm: list[float | None] = [None]
    for index in range(1, len(highs)):
        up_move = highs[index] - highs[index - 1]
        down_move = lows[index - 1] - lows[index]
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0.0)
    smoothed_range = atr(highs, lows, closes, length)
    smoothed_plus = rma(plus_dm, length)
    smoothed_minus = rma(minus_dm, length)
    di_plus: list[float | None] = []
    di_minus: list[float | None] = []
    dx: list[float | None] = []
    held_plus: float | None = None
    held_minus: float | None = None
    for index, average_range in enumerate(smoothed_range):
        plus_value: float | None = None
        minus_value: float | None = None
        if (
            average_range not in (None, 0)
            and smoothed_plus[index] is not None
            and smoothed_minus[index] is not None
        ):
            plus_value = 100.0 * float(smoothed_plus[index]) / float(average_range)
            minus_value = 100.0 * float(smoothed_minus[index]) / float(average_range)
        if plus_value is None:
            plus_value = held_plus
        else:
            held_plus = plus_value
        if minus_value is None:
            minus_value = held_minus
        else:
            held_minus = minus_value
        di_plus.append(plus_value)
        di_minus.append(minus_value)
        if plus_value is None or minus_value is None:
            dx.append(None)
            continue
        total = plus_value + minus_value
        dx.append(abs(plus_value - minus_value) / (1.0 if total == 0 else total))
    adx = [None if value is None else 100.0 * value for value in rma(dx, length)]
    return di_plus, di_minus, adx


def percentrank(values: list[float | None], length: int) -> list[float | None]:
    """Return Pine ``ta.percentrank`` on a 0-100 scale."""

    _require_length(length)
    output: list[float | None] = []
    for index, value in enumerate(values):
        if value is None or index < length:
            output.append(None)
            continue
        window = values[index - length : index]
        if any(item is None for item in window):
            output.append(None)
            continue
        rank = sum(1 for item in window if item is not None and item <= value)
        output.append(100.0 * rank / length)
    return output


def _require_length(length: int) -> None:
    if length <= 0:
        raise ValueError("length must be greater than zero")


def _window_ready(values: list[float | None], start: int, stop: int) -> bool:
    return all(item is not None for item in values[start:stop])
