"""Fee and slippage cost-to-edge entry filter. Causal bars only."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from nasdaq_auto_trader.indicators import IndicatorInputError, atr
from nasdaq_auto_trader.models import Bar

from .config import QuantRiskConfig


REASON_DISABLED = ""
REASON_INPUTS = "cost_edge_inputs_invalid"
REASON_ATR = "cost_edge_atr_unavailable"
REASON_BELOW_MULTIPLE = "cost_edge_below_min_multiple"
REASON_NONPOSITIVE_NET = "cost_edge_net_expected_nonpositive"


@dataclass(frozen=True, slots=True)
class CostEdgeDecision:
    allowed: bool
    reason: str
    expected_move_pct: float
    round_trip_cost_pct: float
    net_expected_pct: float
    atr_value: float | None
    atr_target_pct: float | None
    take_profit_pct: float


def round_trip_cost_pct(
    commission_rate: float,
    slippage_rate: float,
    sec_sell_fee_rate: float = 0.0,
) -> float:
    """Round-trip commission + SEC sell fee + round-trip slippage."""

    return 2.0 * commission_rate + sec_sell_fee_rate + 2.0 * slippage_rate


def expected_move_pct(
    bars: list[Bar],
    price: float,
    take_profit_pct: float,
    atr_take_profit_multiplier: float,
    atr_period: int,
) -> tuple[float, float, float]:
    """Return (expected_move, atr_value, atr_target_pct) from closed bars.

    The configured take-profit is capped by the historical ATR range so the
    estimate cannot assume a move larger than recent realized volatility.
    """

    if (
        not bars
        or not isfinite(price)
        or price <= 0
        or not isfinite(take_profit_pct)
        or take_profit_pct <= 0
        or not isfinite(atr_take_profit_multiplier)
        or atr_take_profit_multiplier <= 0
    ):
        raise ValueError(REASON_INPUTS)
    try:
        atr_value = atr(bars, atr_period)
    except IndicatorInputError as exc:
        raise ValueError(REASON_ATR) from exc
    if not isfinite(atr_value) or atr_value <= 0:
        raise ValueError(REASON_ATR)
    atr_target_pct = atr_take_profit_multiplier * atr_value / price
    expected = min(take_profit_pct, atr_target_pct)
    return expected, atr_value, atr_target_pct


def evaluate_cost_edge(
    bars: list[Bar],
    price: float,
    *,
    take_profit_pct: float,
    atr_take_profit_multiplier: float,
    config: QuantRiskConfig | None = None,
) -> CostEdgeDecision:
    """Allow entry only when causal expected move covers N times round-trip cost."""

    cfg = config or QuantRiskConfig()
    rt_cost = round_trip_cost_pct(cfg.commission_rate, cfg.slippage_rate, cfg.sec_sell_fee_rate)
    try:
        expected, atr_value, atr_target = expected_move_pct(
            bars,
            price,
            take_profit_pct,
            atr_take_profit_multiplier,
            cfg.atr_period,
        )
    except ValueError as exc:
        reason = str(exc) if str(exc) in {REASON_INPUTS, REASON_ATR} else REASON_INPUTS
        return CostEdgeDecision(
            allowed=False,
            reason=reason,
            expected_move_pct=0.0,
            round_trip_cost_pct=rt_cost,
            net_expected_pct=-rt_cost,
            atr_value=None,
            atr_target_pct=None,
            take_profit_pct=take_profit_pct,
        )
    net = expected - rt_cost
    if expected < cfg.min_cost_multiple * rt_cost:
        return CostEdgeDecision(
            False, REASON_BELOW_MULTIPLE, expected, rt_cost, net, atr_value, atr_target, take_profit_pct
        )
    if net <= 0:
        return CostEdgeDecision(
            False, REASON_NONPOSITIVE_NET, expected, rt_cost, net, atr_value, atr_target, take_profit_pct
        )
    return CostEdgeDecision(
        True, REASON_DISABLED, expected, rt_cost, net, atr_value, atr_target, take_profit_pct
    )
