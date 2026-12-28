"""Fixed-fractional integer-share sizing with a hard per-trade risk cap."""

from __future__ import annotations

from dataclasses import dataclass
from math import floor, isfinite

from .config import HARD_MAX_RISK_CAP_PCT, QuantRiskConfig
from .cost_edge import round_trip_cost_pct


REASON_INPUTS = "risk_cap_inputs_invalid"
REASON_ONE_SHARE_RISK = "risk_cap_one_share_exceeds"
REASON_ONE_SHARE_WEIGHT = "risk_cap_one_share_exceeds_allocation"
REASON_CASH = "risk_cap_insufficient_cash"
REASON_ZERO = "risk_cap_quantity_zero"


@dataclass(frozen=True, slots=True)
class SizeDecision:
    allowed: bool
    reason: str
    quantity: int
    planned_loss_usd: float
    risk_budget_usd: float
    risk_per_share_usd: float
    notional_usd: float
    max_allocation_usd: float


def size_integer_position(
    *,
    equity: float,
    cash: float,
    price: float,
    stop_distance: float,
    config: QuantRiskConfig | None = None,
    max_position_weight: float | None = None,
    buying_power: float | None = None,
) -> SizeDecision:
    """Floor whole shares so stop distance plus round-trip cost stays inside the cap.

    A single share that already breaches the risk cap or the allocation weight
    is rejected. Quantity is never rounded up.
    """

    cfg = config or QuantRiskConfig()
    weight = cfg.max_position_weight if max_position_weight is None else max_position_weight
    spendable = cash if buying_power is None else min(cash, buying_power)
    if (
        not all(isfinite(value) for value in (equity, cash, price, stop_distance, weight, spendable))
        or equity <= 0
        or price <= 0
        or stop_distance <= 0
        or weight <= 0
        or spendable < 0
        or cfg.risk_cap_pct > HARD_MAX_RISK_CAP_PCT
    ):
        return SizeDecision(False, REASON_INPUTS, 0, 0.0, 0.0, 0.0, 0.0, 0.0)

    rt_cost_per_share = price * round_trip_cost_pct(cfg.commission_rate, cfg.slippage_rate)
    risk_per_share = stop_distance + rt_cost_per_share
    budget = equity * cfg.risk_cap_pct
    allocation = equity * weight
    one_share_cash = price * (1.0 + cfg.commission_rate + cfg.slippage_rate)

    if risk_per_share > budget + 1e-12:
        return SizeDecision(
            False, REASON_ONE_SHARE_RISK, 0, risk_per_share, budget, risk_per_share, price, allocation
        )
    if price > allocation + 1e-12:
        return SizeDecision(
            False, REASON_ONE_SHARE_WEIGHT, 0, risk_per_share, budget, risk_per_share, price, allocation
        )
    if one_share_cash > spendable + 1e-12:
        return SizeDecision(
            False, REASON_CASH, 0, risk_per_share, budget, risk_per_share, price, allocation
        )

    qty_risk = floor(budget / risk_per_share)
    qty_weight = floor(allocation / price)
    qty_cash = floor(spendable / one_share_cash)
    quantity = int(min(qty_risk, qty_weight, qty_cash))
    if quantity < 1:
        return SizeDecision(
            False, REASON_ZERO, 0, 0.0, budget, risk_per_share, 0.0, allocation
        )

    planned = quantity * risk_per_share
    if planned > budget + 1e-9:
        quantity = int(floor(budget / risk_per_share))
        planned = quantity * risk_per_share
    if quantity < 1 or planned > budget + 1e-9:
        return SizeDecision(
            False, REASON_ONE_SHARE_RISK, 0, planned, budget, risk_per_share, 0.0, allocation
        )
    return SizeDecision(
        True, "", quantity, planned, budget, risk_per_share, quantity * price, allocation
    )


def planned_loss_usd(
    quantity: int,
    price: float,
    stop_distance: float,
    config: QuantRiskConfig | None = None,
) -> float:
    cfg = config or QuantRiskConfig()
    rt = price * round_trip_cost_pct(cfg.commission_rate, cfg.slippage_rate)
    return quantity * (stop_distance + rt)


def enforce_risk_cap(
    *,
    quantity: int,
    equity: float,
    price: float,
    stop_distance: float,
    config: QuantRiskConfig | None = None,
    max_position_weight: float | None = None,
) -> SizeDecision:
    """Shrink or reject an already proposed integer quantity. Never increases size."""

    cfg = config or QuantRiskConfig()
    if quantity < 1:
        return SizeDecision(False, REASON_ZERO, 0, 0.0, equity * cfg.risk_cap_pct, 0.0, 0.0, 0.0)
    sized = size_integer_position(
        equity=equity,
        cash=equity,
        price=price,
        stop_distance=stop_distance,
        config=cfg,
        max_position_weight=max_position_weight,
        buying_power=equity,
    )
    if not sized.allowed:
        return sized
    capped = min(quantity, sized.quantity)
    if capped < 1:
        return SizeDecision(
            False, sized.reason or REASON_ZERO, 0, 0.0, sized.risk_budget_usd,
            sized.risk_per_share_usd, 0.0, sized.max_allocation_usd,
        )
    planned = planned_loss_usd(capped, price, stop_distance, cfg)
    if planned > sized.risk_budget_usd + 1e-9:
        return SizeDecision(
            False, REASON_ONE_SHARE_RISK, 0, planned, sized.risk_budget_usd,
            sized.risk_per_share_usd, 0.0, sized.max_allocation_usd,
        )
    return SizeDecision(
        True, "", capped, planned, sized.risk_budget_usd,
        sized.risk_per_share_usd, capped * price, sized.max_allocation_usd,
    )
