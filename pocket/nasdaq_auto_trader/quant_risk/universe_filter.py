"""Causal volatility and liquidity screen that keeps only top-K candidates."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, log
from typing import Mapping, Sequence

from nasdaq_auto_trader.indicators import IndicatorInputError, atr
from nasdaq_auto_trader.models import Bar

from .config import QuantRiskConfig


REASON_SHORT_HISTORY = "universe_history_short"
REASON_FLAT = "universe_atr_too_low"
REASON_EXTREME = "universe_atr_too_high"
REASON_ILLIQUID = "universe_adv_too_low"
REASON_THIN = "universe_relative_volume_low"
REASON_INVALID = "universe_bars_invalid"


@dataclass(frozen=True, slots=True)
class CandidateMetrics:
    symbol: str
    adv_dollar: float
    relative_volume: float
    atr_pct: float
    score: float
    reason: str = ""


@dataclass(frozen=True, slots=True)
class UniverseFilterResult:
    selected: tuple[str, ...]
    ranked: tuple[CandidateMetrics, ...]
    rejected: tuple[CandidateMetrics, ...]
    as_of: str


def _finite_bar(bar: Bar) -> bool:
    return all(isfinite(value) and value > 0 for value in (bar.open, bar.high, bar.low, bar.close, bar.volume))


def causal_metrics(symbol: str, bars: Sequence[Bar], config: QuantRiskConfig) -> CandidateMetrics:
    """Compute ADV, relative volume, and ATR% from the supplied closed bars only."""

    if len(bars) < max(config.adv_window, config.atr_period + 1):
        return CandidateMetrics(symbol, 0.0, 0.0, 0.0, float("-inf"), REASON_SHORT_HISTORY)
    window = list(bars[-config.adv_window :])
    if any(not _finite_bar(bar) for bar in window) or any(not _finite_bar(bar) for bar in bars[-(config.atr_period + 1) :]):
        return CandidateMetrics(symbol, 0.0, 0.0, 0.0, float("-inf"), REASON_INVALID)
    dollar = [bar.close * bar.volume for bar in window]
    adv = sum(dollar) / len(dollar)
    avg_volume = sum(bar.volume for bar in window) / len(window)
    relative = window[-1].volume / avg_volume if avg_volume > 0 else 0.0
    try:
        atr_value = atr(list(bars), config.atr_period)
    except IndicatorInputError:
        return CandidateMetrics(symbol, adv, relative, 0.0, float("-inf"), REASON_SHORT_HISTORY)
    price = window[-1].close
    atr_pct = atr_value / price if price > 0 else 0.0
    if not all(isfinite(value) for value in (adv, relative, atr_pct)):
        return CandidateMetrics(symbol, 0.0, 0.0, 0.0, float("-inf"), REASON_INVALID)
    if adv < config.min_adv_dollar:
        return CandidateMetrics(symbol, adv, relative, atr_pct, float("-inf"), REASON_ILLIQUID)
    if relative < config.min_relative_volume:
        return CandidateMetrics(symbol, adv, relative, atr_pct, float("-inf"), REASON_THIN)
    if atr_pct < config.min_atr_pct:
        return CandidateMetrics(symbol, adv, relative, atr_pct, float("-inf"), REASON_FLAT)
    if atr_pct > config.max_atr_pct:
        return CandidateMetrics(symbol, adv, relative, atr_pct, float("-inf"), REASON_EXTREME)
    return CandidateMetrics(symbol, adv, relative, atr_pct, 0.0, "")


def _zscores(values: list[float]) -> list[float]:
    if not values:
        return []
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    scale = variance ** 0.5
    if scale <= 1e-12:
        return [0.0] * len(values)
    return [(value - mean) / scale for value in values]


def filter_top_candidates(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    config: QuantRiskConfig | None = None,
    *,
    top_k: int | None = None,
) -> UniverseFilterResult:
    """Rank qualifying names by liquidity and volatility; keep the top K.

    Every metric is computed from the bars the caller passed in. The backtest
    must pass histories through t-1; this function never reads a later bar.
    """

    cfg = config or QuantRiskConfig()
    limit = cfg.top_k if top_k is None else top_k
    measured = [causal_metrics(symbol, bars, cfg) for symbol, bars in sorted(bars_by_symbol.items())]
    rejected = tuple(item for item in measured if item.reason)
    qualified = [item for item in measured if not item.reason]
    as_of = ""
    for bars in bars_by_symbol.values():
        if bars:
            as_of = max(as_of, bars[-1].timestamp)
    if not qualified:
        return UniverseFilterResult((), (), rejected, as_of)

    liquidity = _zscores([log(item.adv_dollar) for item in qualified])
    volatility = _zscores([item.atr_pct for item in qualified])
    activity = _zscores([item.relative_volume for item in qualified])
    ranked_rows = []
    for item, liq, vol, act in zip(qualified, liquidity, volatility, activity):
        score = liq + vol + 0.5 * act
        ranked_rows.append(
            CandidateMetrics(item.symbol, item.adv_dollar, item.relative_volume, item.atr_pct, score, "")
        )
    ranked_rows.sort(key=lambda item: (-item.score, item.symbol))
    selected = tuple(item.symbol for item in ranked_rows[: max(limit, 0)])
    return UniverseFilterResult(selected, tuple(ranked_rows), rejected, as_of)
