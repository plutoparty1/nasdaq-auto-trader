"""Closed-bar AI Agent Lens packets (``ai-agent-lens/v1``).

This is an independent Python port of the MIT-licensed indicator at
https://github.com/roan-maverick/tradingview-indicator-for-ai-agents
(``ai-agent-lens.pine``, blob ``cd5a2b56b93e2e79107606269587d79fa4c96341``,
plus ``docs/SPECIFICATION.md`` and ``docs/PACKET_SCHEMA.md``, read from
GitHub main on 2026-12-03).

Every packet is a function of bars whose close time is at or before that
packet. The caller must pass closed bars only; a still-forming bar is lookahead
and is not accepted as a special case. Higher-timeframe values are taken from
the latest HTF bar whose close is strictly earlier than the chart bar.

Known, intentional differences from the TradingView display:

- Prices stay at full precision. OHLCV does not include a mintick.
- Pine's on-chart format rounding is not applied.
- A bullish or bearish candle whose relative volume is missing scores 6 volume
  points, matching the Pine ternary. The specification's limitations sentence
  describes that case as zero points.
- Session VWAP and the previous day use the UTC date of ``Bar.timestamp``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence

from ..models import Bar
from .clock import format_bar_time, parse_bar_time, timeframe_seconds
from .ta import atr, dmi, ema, macd_histogram, percentrank, rsi, sma


SCHEMA = "ai-agent-lens/v1"
SPEC_PINE_BLOB = "cd5a2b56b93e2e79107606269587d79fa4c96341"


class LensDataError(ValueError):
    """Raised when OHLCV cannot be evaluated as a closed-bar series."""


@dataclass(frozen=True, slots=True)
class LensConfig:
    """Defaults match the Pine inputs published in the specification."""

    score_threshold: int = 70
    block_high_volatility: bool = True
    htf_timeframe: str = "240"
    htf_ema_length: int = 50
    ema_fast: int = 20
    ema_mid: int = 50
    ema_slow: int = 200
    slope_lookback: int = 5
    rsi_length: int = 14
    rsi_overbought: float = 75.0
    rsi_oversold: float = 25.0
    adx_length: int = 14
    adx_trend: float = 20.0
    volume_length: int = 20
    atr_length: int = 14
    atr_percentile_length: int = 100
    high_volatility_percentile: float = 90.0
    swing_length: int = 5
    stop_atr: float = 1.5
    target1_r: float = 1.5
    target2_r: float = 3.0
    recent_candles: int = 5
    chart_timeframe: str = "D"
    exchange: str = "NASDAQ"
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9


def build_risk_map(
    entry: float,
    atr_value: float,
    side: int,
    stop_atr: float = 1.5,
    target1_r: float = 1.5,
    target2_r: float = 3.0,
) -> tuple[float, float, float, float]:
    """Return stop, target 1, target 2 and the 1R distance.

    ``side`` is ``1`` for long and ``-1`` for short. Target 2 is 3R when the
    published multiples are left at their defaults, so reward/risk is 3.
    """

    if side not in (1, -1):
        raise LensDataError("risk-map side must be 1 or -1")
    if atr_value <= 0 or stop_atr <= 0:
        raise LensDataError("ATR risk map requires a positive ATR and stop multiple")
    if side == 1:
        stop = entry - stop_atr * atr_value
        risk = entry - stop
        return stop, entry + target1_r * risk, entry + target2_r * risk, risk
    stop = entry + stop_atr * atr_value
    risk = stop - entry
    return stop, entry - target1_r * risk, entry - target2_r * risk, risk


def score_components(
    *,
    close: float,
    open_: float,
    ema_fast: float,
    ema_mid: float,
    ema_slow: float,
    rsi_value: float | None,
    macd_hist: float | None,
    previous_macd_hist: float | None,
    di_plus: float | None,
    di_minus: float | None,
    adx_value: float | None,
    relative_volume: float | None,
    htf_bias: str,
    rsi_overbought: float = 75.0,
    rsi_oversold: float = 25.0,
    adx_trend: float = 20.0,
) -> dict[str, int]:
    """Return the five long factors, five short factors and both 0-100 scores."""

    long_trend = _trend_points(close, ema_fast, ema_mid, ema_slow, bullish=True)
    short_trend = _trend_points(close, ema_fast, ema_mid, ema_slow, bullish=False)
    long_momentum = _momentum_points(
        rsi_value,
        macd_hist,
        previous_macd_hist,
        bullish=True,
        rsi_overbought=rsi_overbought,
        rsi_oversold=rsi_oversold,
    )
    short_momentum = _momentum_points(
        rsi_value,
        macd_hist,
        previous_macd_hist,
        bullish=False,
        rsi_overbought=rsi_overbought,
        rsi_oversold=rsi_oversold,
    )
    long_strength = _strength_points(di_plus, di_minus, adx_value, adx_trend, bullish=True)
    short_strength = _strength_points(di_plus, di_minus, adx_value, adx_trend, bullish=False)
    long_volume = _volume_points(close > open_, relative_volume)
    short_volume = _volume_points(close < open_, relative_volume)
    long_htf = 20 if htf_bias == "UP" else 10 if htf_bias in {"FLAT", "N/A"} else 0
    short_htf = 20 if htf_bias == "DOWN" else 10 if htf_bias in {"FLAT", "N/A"} else 0
    long_factors = {
        "trend": long_trend,
        "momentum": long_momentum,
        "strength": long_strength,
        "volume": long_volume,
        "htf": long_htf,
    }
    short_factors = {
        "trend": short_trend,
        "momentum": short_momentum,
        "strength": short_strength,
        "volume": short_volume,
        "htf": short_htf,
    }
    return {
        "long": sum(long_factors.values()),
        "short": sum(short_factors.values()),
        "long_trend": long_trend,
        "long_momentum": long_momentum,
        "long_strength": long_strength,
        "long_volume": long_volume,
        "long_htf": long_htf,
        "short_trend": short_trend,
        "short_momentum": short_momentum,
        "short_strength": short_strength,
        "short_volume": short_volume,
        "short_htf": short_htf,
    }


def classify_regime(
    *,
    close: float,
    ema_slow: float,
    previous_ema_slow: float | None,
    adx_value: float | None,
    atr_percentile: float | None,
    adx_trend: float = 20.0,
    high_volatility_percentile: float = 90.0,
) -> str:
    """Return the first matching regime. High volatility wins."""

    if atr_percentile is not None and atr_percentile >= high_volatility_percentile:
        return "HIGH_VOLATILITY"
    trending = (
        previous_ema_slow is not None
        and adx_value is not None
        and adx_value >= adx_trend
    )
    if trending and close > ema_slow and ema_slow > previous_ema_slow:
        return "TREND_UP"
    if trending and close < ema_slow and ema_slow < previous_ema_slow:
        return "TREND_DOWN"
    return "RANGE"


def candle_pattern(
    open_: float,
    high: float,
    low: float,
    close: float,
    previous_open: float | None,
    previous_close: float | None,
    previous_high: float | None,
    previous_low: float | None,
    atr_value: float | None,
) -> str:
    """Return the first matching shape pattern from the specification."""

    span = high - low
    body = abs(close - open_)
    upper = high - max(open_, close)
    lower = min(open_, close) - low
    if span <= 0:
        return "FLAT"
    if (
        previous_open is not None
        and previous_close is not None
        and close > open_
        and previous_close < previous_open
        and close >= previous_open
        and open_ <= previous_close
    ):
        return "BULLISH_ENGULFING"
    if (
        previous_open is not None
        and previous_close is not None
        and close < open_
        and previous_close > previous_open
        and open_ >= previous_close
        and close <= previous_open
    ):
        return "BEARISH_ENGULFING"
    if body / span <= 0.1:
        return "DOJI"
    if lower >= 2 * body and upper <= 0.15 * span:
        return "HAMMER"
    if upper >= 2 * body and lower <= 0.15 * span:
        return "SHOOTING_STAR"
    if body / span >= 0.9:
        return "BULLISH_MARUBOZU" if close > open_ else "BEARISH_MARUBOZU"
    if (
        previous_high is not None
        and previous_low is not None
        and high < previous_high
        and low > previous_low
    ):
        return "INSIDE_BAR"
    if (
        previous_high is not None
        and previous_low is not None
        and high > previous_high
        and low < previous_low
    ):
        return "OUTSIDE_BAR"
    if atr_value is not None and atr_value > 0 and span >= 1.8 * atr_value:
        return "WIDE_RANGE_BULL" if close > open_ else "WIDE_RANGE_BEAR"
    return "NONE"


def aggregate_higher_timeframe(
    bars: Sequence[Bar],
    chart_timeframe: str,
    htf_timeframe: str,
) -> list[Bar]:
    """Aggregate closed chart bars into completed higher-timeframe bars.

    The newest, still-open bucket is omitted. A bucket's timestamp is the close
    of its last chart bar, so a chart bar can see that bucket only after the
    bucket has closed.
    """

    chart_seconds = timeframe_seconds(chart_timeframe)
    htf_seconds = timeframe_seconds(htf_timeframe)
    if htf_seconds <= chart_seconds:
        return []
    order: list[int] = []
    groups: dict[int, list[Bar]] = {}
    for bar in bars:
        bucket = int(parse_bar_time(bar.timestamp).timestamp()) // htf_seconds
        if bucket not in groups:
            order.append(bucket)
            groups[bucket] = []
        groups[bucket].append(bar)
    closed: list[Bar] = []
    for bucket in order[:-1]:
        group = groups[bucket]
        closed.append(
            Bar(
                symbol=group[-1].symbol,
                timestamp=group[-1].timestamp,
                open=group[0].open,
                high=max(item.high for item in group),
                low=min(item.low for item in group),
                close=group[-1].close,
                volume=sum(item.volume for item in group),
            )
        )
    return closed


class AiAgentLens:
    """Build one ``ai-agent-lens/v1`` packet per closed bar."""

    def __init__(self, config: LensConfig | None = None) -> None:
        self.config = config or LensConfig()

    def packets(
        self,
        bars: Sequence[Bar],
        htf_bars: Sequence[Bar] | None = None,
    ) -> list[dict[str, Any]]:
        """Return packets for ``bars``. Index ``i`` uses only ``bars[: i + 1]``."""

        series = _validate_bars(bars)
        if not series:
            return []
        config = self.config
        closes = [bar.close for bar in series]
        highs = [bar.high for bar in series]
        lows = [bar.low for bar in series]
        opens = [bar.open for bar in series]
        volumes = [bar.volume for bar in series]
        fast = ema(closes, config.ema_fast)
        mid = ema(closes, config.ema_mid)
        slow = ema(closes, config.ema_slow)
        rsi_values = rsi(closes, config.rsi_length)
        histogram = macd_histogram(
            closes, config.macd_fast, config.macd_slow, config.macd_signal
        )
        di_plus, di_minus, adx_values = dmi(highs, lows, closes, config.adx_length)
        atr_values = atr(highs, lows, closes, config.atr_length)
        atr_percentiles = percentrank(atr_values, config.atr_percentile_length)
        relative_volume = _relative_volume(volumes, config.volume_length)
        vwap_values = _session_vwap(series)
        previous_highs, previous_lows = _previous_day_levels(series)
        htf_bias = _htf_bias_series(series, htf_bars, config)
        patterns = [
            candle_pattern(
                opens[index],
                highs[index],
                lows[index],
                closes[index],
                opens[index - 1] if index else None,
                closes[index - 1] if index else None,
                highs[index - 1] if index else None,
                lows[index - 1] if index else None,
                atr_values[index],
            )
            for index in range(len(series))
        ]
        scores = [
            score_components(
                close=closes[index],
                open_=opens[index],
                ema_fast=fast[index],
                ema_mid=mid[index],
                ema_slow=slow[index],
                rsi_value=rsi_values[index],
                macd_hist=histogram[index],
                previous_macd_hist=histogram[index - 1] if index else None,
                di_plus=di_plus[index],
                di_minus=di_minus[index],
                adx_value=adx_values[index],
                relative_volume=relative_volume[index],
                htf_bias=htf_bias[index],
                rsi_overbought=config.rsi_overbought,
                rsi_oversold=config.rsi_oversold,
                adx_trend=config.adx_trend,
            )
            for index in range(len(series))
        ]
        regimes = [
            classify_regime(
                close=closes[index],
                ema_slow=slow[index],
                previous_ema_slow=(
                    slow[index - config.slope_lookback]
                    if index >= config.slope_lookback
                    else None
                ),
                adx_value=adx_values[index],
                atr_percentile=atr_percentiles[index],
                adx_trend=config.adx_trend,
                high_volatility_percentile=config.high_volatility_percentile,
            )
            for index in range(len(series))
        ]
        structure = _structure_series(highs, lows, closes, config.swing_length)
        trades = _track_trades(series, scores, regimes, atr_values, config)
        return [
            _packet(
                series=series,
                index=index,
                config=config,
                fast=fast,
                mid=mid,
                slow=slow,
                rsi_values=rsi_values,
                histogram=histogram,
                di_plus=di_plus,
                di_minus=di_minus,
                adx_values=adx_values,
                atr_values=atr_values,
                atr_percentiles=atr_percentiles,
                relative_volume=relative_volume,
                vwap_values=vwap_values,
                previous_highs=previous_highs,
                previous_lows=previous_lows,
                htf_bias=htf_bias,
                patterns=patterns,
                scores=scores,
                regimes=regimes,
                structure=structure,
                trade=trades[index],
            )
            for index in range(len(series))
        ]


def packet_json(packet: dict[str, Any]) -> str:
    """Serialize a packet. ``None`` becomes JSON null and NaN is rejected."""

    return json.dumps(packet, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _packet(
    *,
    series: Sequence[Bar],
    index: int,
    config: LensConfig,
    fast: list[float],
    mid: list[float],
    slow: list[float],
    rsi_values: list[float | None],
    histogram: list[float],
    di_plus: list[float | None],
    di_minus: list[float | None],
    adx_values: list[float | None],
    atr_values: list[float | None],
    atr_percentiles: list[float | None],
    relative_volume: list[float | None],
    vwap_values: list[float | None],
    previous_highs: list[float | None],
    previous_lows: list[float | None],
    htf_bias: list[str],
    patterns: list[str],
    scores: list[dict[str, int]],
    regimes: list[str],
    structure: list[dict[str, Any]],
    trade: dict[str, Any],
) -> dict[str, Any]:
    bar = series[index]
    score = scores[index]
    long_factors = {
        "trend": score["long_trend"],
        "momentum": score["long_momentum"],
        "strength": score["long_strength"],
        "volume": score["long_volume"],
        "htf": score["long_htf"],
    }
    short_factors = {
        "trend": score["short_trend"],
        "momentum": score["short_momentum"],
        "strength": score["short_strength"],
        "volume": score["short_volume"],
        "htf": score["short_htf"],
    }
    symbol = _packet_symbol(bar.symbol, config.exchange)
    ticker = symbol.split(":")[-1]
    side = trade["side"]
    status = trade["status"]
    state_code = (
        f"LENS|{ticker}|{config.chart_timeframe}|{regimes[index]}"
        f"|L{score['long']}|S{score['short']}|{side}:{status}"
    )
    return {
        "schema": SCHEMA,
        "event": trade["event"],
        "symbol": symbol,
        "timeframe": config.chart_timeframe,
        "time": format_bar_time(parse_bar_time(bar.timestamp)),
        "state_code": state_code,
        "candle": _anatomy(series, index, patterns, atr_values, full=True),
        "recent_candles": _recent(series, index, config.recent_candles, patterns, atr_values),
        "regime": regimes[index],
        "trend": {
            "ema_fast": fast[index],
            "ema_mid": mid[index],
            "ema_slow": slow[index],
            "stack": _stack(fast[index], mid[index], slow[index]),
            "slow_slope": _slope(slow, index, config.slope_lookback),
            "htf": config.htf_timeframe,
            "htf_bias": htf_bias[index],
        },
        "momentum": {
            "rsi": rsi_values[index],
            "macd_hist": histogram[index],
            "macd_hist_rising": index > 0 and histogram[index] > histogram[index - 1],
        },
        "strength": {
            "adx": adx_values[index],
            "di_plus": di_plus[index],
            "di_minus": di_minus[index],
        },
        "volatility": {
            "atr": atr_values[index],
            "atr_percentile": atr_percentiles[index],
        },
        "volume": {"relative": relative_volume[index]},
        "structure": structure[index],
        "levels": {
            "prev_day_high": previous_highs[index],
            "prev_day_low": previous_lows[index],
            "vwap": vwap_values[index],
        },
        "scores": {
            "long": score["long"],
            "short": score["short"],
            "threshold": config.score_threshold,
            "long_factors": long_factors,
            "short_factors": short_factors,
        },
        "trade": {
            "side": side,
            "status": status,
            "entry": trade["entry"],
            "stop": trade["stop"],
            "target_1": trade["target_1"],
            "target_2": trade["target_2"],
            "bars_since_entry": trade["bars_since_entry"],
        },
        "last_setup": {
            "side": trade["last_setup_side"],
            "bars_ago": trade["last_setup_bars_ago"],
        },
    }


def _anatomy(
    series: Sequence[Bar],
    index: int,
    patterns: list[str],
    atr_values: list[float | None],
    *,
    full: bool,
) -> dict[str, Any]:
    bar = series[index]
    previous = series[index - 1] if index else None
    span = bar.high - bar.low
    direction = "bull" if bar.close > bar.open else "bear" if bar.close < bar.open else "flat"
    body_pct = abs(bar.close - bar.open) / span * 100.0 if span > 0 else 0.0
    atr_value = atr_values[index]
    range_atr = span / atr_value if atr_value is not None and atr_value > 0 else None
    if not full:
        return {
            "o": bar.open,
            "h": bar.high,
            "l": bar.low,
            "c": bar.close,
            "v": bar.volume,
            "dir": direction,
            "body_pct": body_pct,
            "range_atr": range_atr,
            "pattern": patterns[index],
        }
    return {
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "direction": direction,
        "body_pct": body_pct,
        "upper_wick_pct": (
            (bar.high - max(bar.open, bar.close)) / span * 100.0 if span > 0 else 0.0
        ),
        "lower_wick_pct": (
            (min(bar.open, bar.close) - bar.low) / span * 100.0 if span > 0 else 0.0
        ),
        "range_atr": range_atr,
        "close_position_pct": (bar.close - bar.low) / span * 100.0 if span > 0 else 50.0,
        "gap_pct": (
            (bar.open - previous.close) / previous.close * 100.0
            if previous is not None and previous.close > 0
            else None
        ),
        "closed_above_prev_high": previous is not None and bar.close > previous.high,
        "closed_below_prev_low": previous is not None and bar.close < previous.low,
        "pattern": patterns[index],
    }


def _recent(
    series: Sequence[Bar],
    index: int,
    count: int,
    patterns: list[str],
    atr_values: list[float | None],
) -> list[dict[str, Any]]:
    start = max(0, index - count + 1)
    candles: list[dict[str, Any]] = []
    for cursor in range(start, index + 1):
        body = _anatomy(series, cursor, patterns, atr_values, full=False)
        candles.append({"bars_ago": index - cursor, **body})
    return candles


def _track_trades(
    bars: Sequence[Bar],
    scores: list[dict[str, int]],
    regimes: list[str],
    atr_values: list[float | None],
    config: LensConfig,
) -> list[dict[str, Any]]:
    """Port the Pine closed-bar setup and trade state machine."""

    t_side = 0
    t_side_str = "NONE"
    t_status = "NONE"
    t_entry: float | None = None
    t_stop: float | None = None
    t_t1: float | None = None
    t_t2: float | None = None
    t_bar: int | None = None
    last_sig_bar: int | None = None
    last_sig_side = "NONE"
    states: list[dict[str, Any]] = []
    for index, bar in enumerate(bars):
        status_before = t_status
        opened_long = False
        opened_short = False
        previous_long = scores[index - 1]["long"] if index else None
        previous_short = scores[index - 1]["short"] if index else None
        long_cond = (
            previous_long is not None
            and scores[index]["long"] >= config.score_threshold
            and previous_long < config.score_threshold
            and regimes[index] != "TREND_DOWN"
            and not (config.block_high_volatility and regimes[index] == "HIGH_VOLATILITY")
        )
        short_cond = (
            previous_short is not None
            and scores[index]["short"] >= config.score_threshold
            and previous_short < config.score_threshold
            and regimes[index] != "TREND_UP"
            and not (config.block_high_volatility and regimes[index] == "HIGH_VOLATILITY")
        )
        long_sig = long_cond and not short_cond
        short_sig = short_cond and not long_cond
        if (
            t_side != 0
            and t_bar is not None
            and index > t_bar
            and t_stop is not None
            and t_t1 is not None
            and t_t2 is not None
        ):
            if t_side == 1:
                if bar.low <= t_stop:
                    t_status = "STOPPED_AFTER_T1" if t_status == "TARGET_1_HIT" else "STOPPED"
                    t_side = 0
                elif bar.high >= t_t2:
                    t_status = "TARGET_2_HIT"
                    t_side = 0
                elif bar.high >= t_t1 and t_status == "ACTIVE":
                    t_status = "TARGET_1_HIT"
            elif bar.high >= t_stop:
                t_status = "STOPPED_AFTER_T1" if t_status == "TARGET_1_HIT" else "STOPPED"
                t_side = 0
            elif bar.low <= t_t2:
                t_status = "TARGET_2_HIT"
                t_side = 0
            elif bar.low <= t_t1 and t_status == "ACTIVE":
                t_status = "TARGET_1_HIT"
        if long_sig and t_side != 1:
            opened_long = True
            t_side = 1
            t_side_str = "LONG"
            t_entry = bar.close
            t_stop, t_t1, t_t2 = _levels(bar.close, atr_values[index], 1, config)
            t_bar = index
            t_status = "ACTIVE"
            last_sig_bar = index
            last_sig_side = "LONG"
        elif short_sig and t_side != -1:
            opened_short = True
            t_side = -1
            t_side_str = "SHORT"
            t_entry = bar.close
            t_stop, t_t1, t_t2 = _levels(bar.close, atr_values[index], -1, config)
            t_bar = index
            t_status = "ACTIVE"
            last_sig_bar = index
            last_sig_side = "SHORT"
        trade_update = t_status != status_before and not opened_long and not opened_short
        if opened_long:
            event = "LONG_SETUP"
        elif opened_short:
            event = "SHORT_SETUP"
        elif trade_update:
            event = "TRADE_UPDATE"
        else:
            event = "BAR_CLOSE"
        states.append(
            {
                "event": event,
                "side": t_side_str,
                "status": t_status,
                "entry": t_entry,
                "stop": t_stop,
                "target_1": t_t1,
                "target_2": t_t2,
                "bars_since_entry": None if t_bar is None else index - t_bar,
                "last_setup_side": last_sig_side,
                "last_setup_bars_ago": None if last_sig_bar is None else index - last_sig_bar,
            }
        )
    return states


def _levels(
    entry: float,
    atr_value: float | None,
    side: int,
    config: LensConfig,
) -> tuple[float | None, float | None, float | None]:
    if atr_value is None or atr_value <= 0:
        return None, None, None
    stop, target_1, target_2, _risk = build_risk_map(
        entry,
        atr_value,
        side,
        config.stop_atr,
        config.target1_r,
        config.target2_r,
    )
    return stop, target_1, target_2


def _structure_series(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    swing: int,
) -> list[dict[str, Any]]:
    swing_high_1: float | None = None
    swing_high_2: float | None = None
    swing_low_1: float | None = None
    swing_low_2: float | None = None
    output: list[dict[str, Any]] = []
    for index, close in enumerate(closes):
        pivot_high = _pivot_high(highs, index, swing)
        pivot_low = _pivot_low(lows, index, swing)
        if pivot_high is not None:
            swing_high_2 = swing_high_1
            swing_high_1 = pivot_high
        if pivot_low is not None:
            swing_low_2 = swing_low_1
            swing_low_1 = pivot_low
        if (
            swing_high_1 is not None
            and swing_high_2 is not None
            and swing_low_1 is not None
            and swing_low_2 is not None
            and swing_high_1 > swing_high_2
            and swing_low_1 > swing_low_2
        ):
            bias = "BULLISH"
        elif (
            swing_high_1 is not None
            and swing_high_2 is not None
            and swing_low_1 is not None
            and swing_low_2 is not None
            and swing_high_1 < swing_high_2
            and swing_low_1 < swing_low_2
        ):
            bias = "BEARISH"
        else:
            bias = "MIXED"
        previous_close = closes[index - 1] if index else None
        break_up = (
            swing_high_1 is not None
            and previous_close is not None
            and close > swing_high_1
            and previous_close <= swing_high_1
        )
        break_down = (
            swing_low_1 is not None
            and previous_close is not None
            and close < swing_low_1
            and previous_close >= swing_low_1
        )
        output.append(
            {
                "bias": bias,
                "event": "BREAK_UP" if break_up else "BREAK_DOWN" if break_down else "NONE",
                "last_swing_high": swing_high_1,
                "last_swing_low": swing_low_1,
            }
        )
    return output


def _pivot_high(highs: list[float], index: int, swing: int) -> float | None:
    pivot = index - swing
    if pivot - swing < 0:
        return None
    price = highs[pivot]
    for cursor in range(pivot - swing, pivot + swing + 1):
        if cursor != pivot and highs[cursor] >= price:
            return None
    return price


def _pivot_low(lows: list[float], index: int, swing: int) -> float | None:
    pivot = index - swing
    if pivot - swing < 0:
        return None
    price = lows[pivot]
    for cursor in range(pivot - swing, pivot + swing + 1):
        if cursor != pivot and lows[cursor] <= price:
            return None
    return price


def _htf_bias_series(
    bars: Sequence[Bar],
    htf_bars: Sequence[Bar] | None,
    config: LensConfig,
) -> list[str]:
    if timeframe_seconds(config.htf_timeframe) <= timeframe_seconds(config.chart_timeframe):
        return ["N/A"] * len(bars)
    if not htf_bars:
        return ["N/A"] * len(bars)
    higher = _validate_bars(htf_bars)
    closes = [bar.close for bar in higher]
    ema_values = ema(closes, config.htf_ema_length)
    times = [parse_bar_time(bar.timestamp) for bar in higher]
    output: list[str] = []
    for bar in bars:
        current = parse_bar_time(bar.timestamp)
        chosen: int | None = None
        for cursor, htf_time in enumerate(times):
            if htf_time < current:
                chosen = cursor
            else:
                break
        if chosen is None:
            output.append("FLAT")
            continue
        if closes[chosen] > ema_values[chosen]:
            output.append("UP")
        elif closes[chosen] < ema_values[chosen]:
            output.append("DOWN")
        else:
            output.append("FLAT")
    return output


def _relative_volume(volumes: list[float], length: int) -> list[float | None]:
    averages = sma(volumes, length)
    output: list[float | None] = []
    for volume, average in zip(volumes, averages):
        if average is None or average <= 0:
            output.append(None)
        else:
            output.append(volume / average)
    return output


def _session_vwap(bars: Sequence[Bar]) -> list[float | None]:
    output: list[float | None] = []
    cumulative_price = 0.0
    cumulative_volume = 0.0
    current_day = None
    for bar in bars:
        day = parse_bar_time(bar.timestamp).date()
        if day != current_day:
            current_day = day
            cumulative_price = 0.0
            cumulative_volume = 0.0
        typical = (bar.high + bar.low + bar.close) / 3.0
        cumulative_price += typical * bar.volume
        cumulative_volume += bar.volume
        output.append(None if cumulative_volume <= 0 else cumulative_price / cumulative_volume)
    return output


def _previous_day_levels(
    bars: Sequence[Bar],
) -> tuple[list[float | None], list[float | None]]:
    highs: list[float | None] = []
    lows: list[float | None] = []
    current_day = None
    session_high = 0.0
    session_low = 0.0
    previous_high: float | None = None
    previous_low: float | None = None
    for bar in bars:
        day = parse_bar_time(bar.timestamp).date()
        if current_day is None:
            current_day = day
            session_high = bar.high
            session_low = bar.low
            highs.append(None)
            lows.append(None)
            continue
        if day != current_day:
            previous_high = session_high
            previous_low = session_low
            current_day = day
            session_high = bar.high
            session_low = bar.low
        else:
            session_high = max(session_high, bar.high)
            session_low = min(session_low, bar.low)
        highs.append(previous_high)
        lows.append(previous_low)
    return highs, lows


def _stack(fast: float, mid: float, slow: float) -> str:
    if fast > mid > slow:
        return "BULLISH"
    if fast < mid < slow:
        return "BEARISH"
    return "MIXED"


def _slope(slow: list[float], index: int, lookback: int) -> str:
    if index < lookback:
        return "FLAT"
    if slow[index] > slow[index - lookback]:
        return "RISING"
    if slow[index] < slow[index - lookback]:
        return "FALLING"
    return "FLAT"


def _trend_points(
    close: float,
    ema_fast: float,
    ema_mid: float,
    ema_slow: float,
    *,
    bullish: bool,
) -> int:
    if bullish:
        return (
            (7 if ema_fast > ema_mid else 0)
            + (7 if ema_mid > ema_slow else 0)
            + (6 if close > ema_fast else 0)
        )
    return (
        (7 if ema_fast < ema_mid else 0)
        + (7 if ema_mid < ema_slow else 0)
        + (6 if close < ema_fast else 0)
    )


def _momentum_points(
    rsi_value: float | None,
    macd_hist: float | None,
    previous_macd_hist: float | None,
    *,
    bullish: bool,
    rsi_overbought: float,
    rsi_oversold: float,
) -> int:
    points = 0
    if rsi_value is not None:
        if bullish and rsi_value > 50:
            points += 4 if rsi_value >= rsi_overbought else 10
        elif not bullish and rsi_value < 50:
            points += 4 if rsi_value <= rsi_oversold else 10
    if macd_hist is not None and previous_macd_hist is not None:
        if bullish and macd_hist > previous_macd_hist:
            points += 5
        elif not bullish and macd_hist < previous_macd_hist:
            points += 5
    elif macd_hist is not None and previous_macd_hist is None:
        points += 0
    if macd_hist is not None:
        if bullish and macd_hist > 0:
            points += 5
        elif not bullish and macd_hist < 0:
            points += 5
    return points


def _strength_points(
    di_plus: float | None,
    di_minus: float | None,
    adx_value: float | None,
    adx_trend: float,
    *,
    bullish: bool,
) -> int:
    if di_plus is None or di_minus is None:
        return 0
    if bullish and di_plus > di_minus:
        return 20 if adx_value is not None and adx_value >= adx_trend else 10
    if not bullish and di_minus > di_plus:
        return 20 if adx_value is not None and adx_value >= adx_trend else 10
    return 0


def _volume_points(directional: bool, relative_volume: float | None) -> int:
    if directional and relative_volume is not None and relative_volume >= 1.5:
        return 20
    if directional and relative_volume is not None and relative_volume >= 1.0:
        return 12
    if directional:
        return 6
    return 0


def _packet_symbol(symbol: str, exchange: str) -> str:
    if ":" in symbol:
        return symbol
    return f"{exchange}:{symbol}"


def _validate_bars(bars: Sequence[Bar]) -> list[Bar]:
    series = list(bars)
    previous: datetime | None = None
    symbol = series[0].symbol if series else None
    for bar in series:
        if symbol is not None and bar.symbol != symbol:
            raise LensDataError("a lens series must contain one symbol")
        if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(
            bar.open, bar.close, bar.high
        ):
            raise LensDataError(f"invalid OHLC at {bar.timestamp}")
        if bar.volume < 0:
            raise LensDataError(f"volume must be non-negative at {bar.timestamp}")
        current = parse_bar_time(bar.timestamp)
        if previous is not None and current <= previous:
            raise LensDataError("bar timestamps must be strictly increasing")
        previous = current
    return series

