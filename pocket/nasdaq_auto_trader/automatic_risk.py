from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

from .ai_quant_lab.artifact_paths import StrategyArtifactPaths
from .automatic_risk_config import (
    AutomaticRiskConfigBlock,
    load_automatic_risk_config,
)
from .models import AccountSnapshot, OrderRequest, Position, TradeDecision
from .quant_data.symbol_selector import ResolvedStrategy
from .risk import RiskConfig


@dataclass(frozen=True, slots=True)
class AutomaticRiskLimits:
    max_single_position_pct: float
    max_total_exposure_pct: float | None
    max_order_notional: float
    max_orders_per_day: int
    risk_per_trade_pct: float
    max_daily_loss_pct: float = 0.02
    cash_only_portfolio: bool = False


@dataclass(frozen=True, slots=True)
class AutomaticRiskBlock:
    reason: str


@dataclass(slots=True)  # noqa: MUTABLE_OK
class CycleReservationLedger:
    buy_notional: float = 0.0
    buy_notional_by_symbol: dict[str, float] = field(default_factory=dict)
    buy_qty_by_symbol: dict[str, float] = field(default_factory=dict)

    def adjusted_account(self, account: AccountSnapshot) -> AccountSnapshot:
        return AccountSnapshot(
            cash=max(account.cash - self.buy_notional, 0.0),
            equity=account.equity,
            buying_power=max(account.buying_power - self.buy_notional, 0.0),
        )

    def adjusted_position(
        self,
        symbol: str,
        position: Position | None,
    ) -> Position | None:
        reserved_qty = self.buy_qty_by_symbol.get(symbol, 0.0)
        reserved_value = self.buy_notional_by_symbol.get(symbol, 0.0)
        if reserved_qty <= 0 and reserved_value <= 0:
            return position
        return Position(
            symbol=symbol,
            qty=(position.qty if position is not None else 0.0) + reserved_qty,
            market_value=(
                position.market_value if position is not None else 0.0
            )
            + reserved_value,
            avg_entry_price=position.avg_entry_price if position is not None else 0.0,
        )

    def apply_limits(
        self,
        order: OrderRequest,
        decision: TradeDecision,
        latest_price: float,
        account: AccountSnapshot,
        positions: dict[str, Position],
        limits: AutomaticRiskLimits,
        submitted_order_count: int,
        starting_equity: float | None,
        *,
        integer_quantity_enabled: bool = False,
        estimated_roundtrip_cost_pct: float = 0.0,
        estimated_roundtrip_minimum_cost_usd: float = 0.0,
        estimated_sell_tax_pct: float = 0.0,
    ) -> tuple[OrderRequest, str]:
        if (
            limits.max_orders_per_day > 0
            and submitted_order_count >= limits.max_orders_per_day
        ):
            return order, "learned_daily_order_limit_reached"
        if not _valid_order(order, latest_price):
            return order, "learned_order_notional_invalid"
        account_values = (account.cash, account.equity, account.buying_power)
        if any(not math.isfinite(value) or value < 0 for value in account_values):
            return order, "learned_exposure_state_unavailable"
        if any(
            not math.isfinite(position.qty)
            or not math.isfinite(position.market_value)
            or position.qty < 0
            or position.market_value < 0
            for position in positions.values()
        ):
            return order, "learned_exposure_state_unavailable"
        if order.side != "buy":
            return order, ""
        if (
            starting_equity is None
            or not math.isfinite(starting_equity)
            or starting_equity <= 0
        ):
            return order, "learned_daily_loss_state_unavailable"
        if account.equity <= starting_equity * (1 - limits.max_daily_loss_pct):
            return order, "learned_daily_loss_limit_reached"
        notional = order_notional(order, latest_price)
        if not math.isfinite(notional) or notional <= 0:
            return order, "learned_order_notional_invalid"
        if account.equity <= 0:
            return order, "learned_exposure_state_unavailable"
        total = limits.max_total_exposure_pct
        if limits.cash_only_portfolio is True:
            if not integer_quantity_enabled or total is not None:
                return order, "learned_exposure_policy_invalid"
            # This is a raw funding ceiling. The Pocket risk manager and the
            # final broker-backed order check also apply reserve and fees.
            portfolio_cap = (
                max(min(account.cash, account.buying_power) - self.buy_notional, 0.0),
                "learned_cash_capacity_insufficient",
            )
        else:
            if (limits.cash_only_portfolio is not False or type(total) not in (int, float)
                    or not math.isfinite(total) or not 0 < total <= 1):
                return order, "learned_exposure_policy_invalid"
            current_exposure = sum(position.market_value for position in positions.values())
            portfolio_cap = (
                max(account.equity * total - current_exposure - self.buy_notional, 0.0),
                "learned_total_exposure_limit_reached",
            )
        current_symbol = positions.get(order.symbol)
        current_value = current_symbol.market_value if current_symbol is not None else 0.0
        single_available = max(
            account.equity * limits.max_single_position_pct
            - max(current_value, 0.0)
            - self.buy_notional_by_symbol.get(order.symbol, 0.0),
            0.0,
        )
        risk_available = math.inf
        if decision.risk_per_share is not None and decision.risk_per_share > 0:
            risk_available = (
                account.equity
                * limits.risk_per_trade_pct
                * latest_price
                / decision.risk_per_share
                if latest_price > 0
                else 0.0
            )
        if integer_quantity_enabled:
            if (decision.risk_per_share is None or decision.risk_per_share <= 0
                    or not math.isfinite(estimated_roundtrip_cost_pct)
                    or estimated_roundtrip_cost_pct < 0
                    or not math.isfinite(estimated_roundtrip_minimum_cost_usd)
                    or estimated_roundtrip_minimum_cost_usd < 0
                    or not math.isfinite(estimated_sell_tax_pct) or estimated_sell_tax_pct < 0
                    or order.qty is None or int(order.qty) != order.qty):
                return order, "learned_order_risk_unavailable"
            budget = account.equity * limits.risk_per_trade_pct
            risk_available = max(min(
                budget / (decision.risk_per_share + latest_price * (estimated_roundtrip_cost_pct + estimated_sell_tax_pct)),
                (budget - estimated_roundtrip_minimum_cost_usd) / (decision.risk_per_share + latest_price * estimated_sell_tax_pct),
            ), 0) * latest_price
        caps = (
            (limits.max_order_notional, "learned_max_order_notional_reached"),
            portfolio_cap,
            (single_available, "learned_single_position_limit_reached"),
            (risk_available, "learned_risk_per_trade_limit_reached"),
        )
        allowed, reason = min(caps, key=lambda item: item[0])
        if notional <= allowed:
            return order, ""
        if integer_quantity_enabled and order.qty is not None:
            quantity = math.floor(allowed / latest_price)
            if quantity > 0:
                return replace(order, qty=float(min(quantity, order.qty))), ""
            return order, reason
        capped_notional = math.floor(allowed * 100) / 100
        if order.notional is not None and capped_notional >= 0.01:
            return replace(order, notional=capped_notional), ""
        return order, reason

    def reserve(
        self,
        order: OrderRequest,
        latest_price: float,
    ) -> None:
        if order.side != "buy":
            return
        notional = order_notional(order, latest_price)
        quantity = order.qty or (
            notional / latest_price if latest_price > 0 else 0.0
        )
        self.buy_notional += notional
        self.buy_notional_by_symbol[order.symbol] = (
            self.buy_notional_by_symbol.get(order.symbol, 0.0) + notional
        )
        self.buy_qty_by_symbol[order.symbol] = (
            self.buy_qty_by_symbol.get(order.symbol, 0.0) + quantity
        )


def resolve_automatic_risk_limits(
    paths: StrategyArtifactPaths,
    resolved: ResolvedStrategy,
    *,
    candidate_risk: RiskConfig | None = None,
) -> AutomaticRiskLimits | AutomaticRiskBlock:
    config = load_automatic_risk_config(paths.ai_config_path)
    if isinstance(config, AutomaticRiskConfigBlock):
        return AutomaticRiskBlock("ai_quant_config_invalid")
    controls = resolved.spec.risk_controls
    if not all(
        (
            controls.use_kill_switch,
            controls.block_if_data_stale,
            controls.block_if_spread_abnormal,
            controls.block_if_daily_loss_limit,
            controls.block_before_market_close,
            config.kill_switch_enabled,
            config.fail_closed,
        )
    ):
        return AutomaticRiskBlock("strategy_risk_controls_incomplete")
    sizing = resolved.spec.position_sizing
    limits = AutomaticRiskLimits(
        max_single_position_pct=min(
            config.max_single_position_pct,
            sizing.max_single_position_pct,
        ),
        max_total_exposure_pct=config.max_total_exposure_pct,
        max_order_notional=config.max_order_notional,
        max_orders_per_day=config.max_orders_per_day,
        risk_per_trade_pct=sizing.risk_per_trade_pct,
        max_daily_loss_pct=config.max_daily_loss_pct,
    )
    if candidate_risk is not None and candidate_risk.cash_only_portfolio is not False:
        if (candidate_risk.cash_only_portfolio is not True
                or not candidate_risk.integer_quantity_enabled
                or candidate_risk.max_total_exposure_pct is not None):
            return AutomaticRiskBlock("candidate_total_exposure_policy_invalid")
        return replace(limits,
                       max_single_position_pct=min(limits.max_single_position_pct, candidate_risk.max_position_pct),
                       max_total_exposure_pct=None,
                       cash_only_portfolio=True,
                       risk_per_trade_pct=min(limits.risk_per_trade_pct, candidate_risk.risk_per_trade_pct),
                       max_order_notional=min(limits.max_order_notional, candidate_risk.max_order_notional or 35, 35))
    if candidate_risk is not None and candidate_risk.integer_quantity_enabled:
        total = candidate_risk.max_total_exposure_pct
        if total is None or not math.isfinite(total) or not 0 < total <= .30:
            return AutomaticRiskBlock("candidate_total_exposure_policy_invalid")
        return replace(limits,
                       max_single_position_pct=min(limits.max_single_position_pct, candidate_risk.max_position_pct, total),
                       max_total_exposure_pct=min(limits.max_total_exposure_pct, total),
                       risk_per_trade_pct=min(limits.risk_per_trade_pct, candidate_risk.risk_per_trade_pct),
                       max_order_notional=min(limits.max_order_notional, candidate_risk.max_order_notional or 35, 35))
    return limits



def order_notional(order: OrderRequest, latest_price: float) -> float:
    if order.notional is not None:
        return max(order.notional, 0.0)
    return max((order.qty or 0.0) * latest_price, 0.0)


def _valid_order(order: OrderRequest, latest_price: float) -> bool:
    if order.side == "buy" and (
        not math.isfinite(latest_price) or latest_price <= 0
    ):
        return False
    quantity_valid = order.qty is None or (
        math.isfinite(order.qty) and order.qty > 0
    )
    notional_valid = order.notional is None or (
        math.isfinite(order.notional) and order.notional > 0
    )
    has_exactly_one_size = (order.qty is None) != (order.notional is None)
    return quantity_valid and notional_valid and has_exactly_one_size
