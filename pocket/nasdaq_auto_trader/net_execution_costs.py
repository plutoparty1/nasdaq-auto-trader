"""Cost arithmetic shared by entry screening and true net-profit exits.

Targets are policy thresholds, never forecasts of attainable profit.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from math import isfinite

from .indicators import atr
from .live_authorization import broker_authorization_digest
from .settled_fee_collection import fee_cache_path
from .settled_fee_observations import load_fee_observations

PROFIT_REASONS = frozenset({"fixed_take_profit", "atr_take_profit", "trailing_profit_protection"})


def decimal(value):
    if isinstance(value, bool):
        raise ValueError("cost_input_invalid")
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("cost_input_invalid")
    return result


def cents(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


@dataclass(frozen=True)
class CostBreakdown:
    gross_profit: Decimal
    buy_fee: Decimal
    sell_fee: Decimal
    sell_charges: Decimal
    spread_allowance: Decimal
    slippage_allowance: Decimal
    reserve_floor: Decimal
    total_cost: Decimal
    net_profit: Decimal
    buy_fee_source: str

    def evidence(self):
        return {key: str(value) for key, value in asdict(self).items()}


class NetExecutionCostModel:
    def __init__(self, *, commission_rate, minimum_fee, sell_tax_rate, slippage_rate,
                 observations=None, risk=None, capital_usd=None, sell_charge_floor=0):
        self.observations, self.risk, self.capital_usd = observations, risk, capital_usd
        self.commission = max(decimal(commission_rate), observations.domestic_rate_upper if observations else Decimal(0))
        self.minimum = decimal(minimum_fee)
        self.tax = decimal(sell_tax_rate)
        self.slippage = decimal(slippage_rate)
        # The broker reported a USD 0.01 foreign sell charge in the observed
        # sample. Retain a conservative planning floor if observations expire.
        self.foreign_floor = max(Decimal("0.01"), decimal(sell_charge_floor),
                                 observations.foreign_sell_floor if observations else Decimal(0))

    def estimate(self, symbol, quantity, entry, exit_price, bid, ask, *, for_entry=False, entry_date=None):
        qty, buy, sell, bid, ask = map(decimal, (quantity, entry, exit_price, bid, ask))
        if min(qty, buy, sell, bid, ask) <= 0 or ask < bid:
            raise ValueError("cost_quote_invalid")
        buy_value, sell_value = buy * qty, sell * qty
        paid = self.observations.paid_buy_cost(symbol, quantity, entry, entry_date) if self.observations and not for_entry else None
        buy_fee = paid if paid is not None else cents(max(buy_value * self.commission, self.minimum))
        sell_fee = cents(max(sell_value * self.commission, self.minimum))
        sell_charges = cents(max(sell_value * self.tax, self.foreign_floor))
        # Full quoted spread is a conservative round-trip allowance in addition
        # to marking execution at ask/bid. It is an estimate, not a paid fee.
        spread = (ask - bid) * qty
        slip = (buy_value + sell_value) * self.slippage
        floor = Decimal(0)
        if for_entry and self.risk is not None:
            floor = max(buy_value * decimal(self.risk.estimated_roundtrip_cost_pct),
                        decimal(self.risk.estimated_roundtrip_minimum_cost_usd)) + buy_value * decimal(self.risk.estimated_sell_tax_pct)
        total = max(buy_fee + sell_fee + sell_charges + spread + slip, floor)
        gross = sell_value - buy_value
        return CostBreakdown(gross, buy_fee, sell_fee, sell_charges, spread, slip, floor, total, gross - total,
                             "actual_settled_buy_charge" if paid is not None else "estimated_future_or_unmatched_buy_charge")

    def target_price(self, entry, bars, strategy):
        price = decimal(entry)
        targets = []
        if 0 < strategy.take_profit_pct < 1:
            targets.append(price * (1 + decimal(strategy.take_profit_pct)))
        if len(bars) >= strategy.atr_period + 1 and strategy.atr_take_profit_multiplier > 0:
            value = atr(bars, strategy.atr_period)
            if isfinite(value) and value > 0:
                distance = max(decimal(value) * decimal(strategy.atr_take_profit_multiplier),
                               price * decimal(strategy.atr_take_profit_floor_pct))
                targets.append(price + distance)
        if not targets:
            raise ValueError("entry_profit_target_unavailable")
        return min(targets)

    def check_entry(self, symbol, quantity, entry, bid, ask, bars, strategy, account, now):
        if self.observations is None or not self.observations.fresh(now):
            return "entry_settled_fee_evidence_unavailable", {"status": "missing_or_stale_actual_fee_observations"}
        try:
            target = self.target_price(entry, bars, strategy)
            estimate = self.estimate(symbol, quantity, entry, target, bid, ask, for_entry=True)
            evidence = {**estimate.evidence(), "target_price": str(target), "target_kind": "earliest_fixed_or_ATR_profit_threshold_not_forecast",
                        "actual_fee_source": self.observations.evidence_digest}
            if estimate.net_profit <= 0:
                return "entry_net_profit_nonpositive", evidence
            if self.risk is not None:
                capital = min(account.equity, self.capital_usd) if self.capital_usd is not None else account.equity
                budget = decimal(capital) * decimal(self.risk.risk_per_trade_pct)
                loss = decimal(entry) * decimal(quantity) * decimal(strategy.stop_loss_pct) + estimate.total_cost
                evidence.update({"planned_loss_including_cost": str(loss), "risk_budget": str(budget)})
                if loss > budget:
                    return "entry_cost_risk_capacity", evidence
            return "", evidence
        except (ValueError, ArithmeticError):
            return "entry_cost_inputs_invalid", {}


def build_cost_model(runtime, pocket_settings=None, now=None):
    from .production_fees import load_fee_schedule
    fees = load_fee_schedule(runtime)
    now = now or datetime.now(timezone.utc)
    observations = load_fee_observations(fee_cache_path(runtime), broker_authorization_digest(runtime.config), now)
    risk = runtime.config.risk
    return NetExecutionCostModel(
        commission_rate=fees.commission_rate if fees else max(risk.estimated_roundtrip_cost_pct / 2, .003),
        minimum_fee=fees.minimum_fee_usd if fees else max(risk.estimated_roundtrip_minimum_cost_usd / 2, .02),
        sell_tax_rate=fees.tax_rate if fees else max(risk.estimated_sell_tax_pct, .0001),
        slippage_rate=pocket_settings.slippage_pct / 100 if pocket_settings else .001,
        observations=observations, risk=risk, capital_usd=None,
        sell_charge_floor=(getattr(fees, "sell_charge_floor_usd", None) or 0))
