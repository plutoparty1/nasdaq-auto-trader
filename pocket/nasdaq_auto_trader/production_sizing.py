from __future__ import annotations

from dataclasses import replace
from typing import Final

from .ai_quant_lab.types import JsonObject
from .config import AppConfig
from .config_settings import TradingSettings
from .models import AccountSnapshot, TradeDecision
from .production_fees import FeeSchedule, load_fee_schedule
from .production_runtime import ProductionRuntime
from .risk import RiskManager

CANDIDATE_POLICY_ID: Final = "whole-share-risk-budget-v1"


def candidate_configuration(
    config: AppConfig, settings: TradingSettings, fees: FeeSchedule | None = None,
) -> tuple[AppConfig, TradingSettings]:
    cost_pct = max(config.risk.estimated_roundtrip_cost_pct,2*fees.commission_rate) if fees is not None else config.risk.estimated_roundtrip_cost_pct
    minimum_cost = max(config.risk.estimated_roundtrip_minimum_cost_usd,2*fees.minimum_fee_usd) if fees is not None else config.risk.estimated_roundtrip_minimum_cost_usd
    risk = replace(config.risk, integer_quantity_enabled=True, order_qty=None,
                   max_position_qty=None, allow_additional_buy=False,
                   max_position_pct=min(config.risk.max_position_pct, .30),
                   max_total_exposure_pct=min(config.risk.max_total_exposure_pct or .30, .30),
                   cash_only_portfolio=False,
                   risk_per_trade_pct=min(config.risk.risk_per_trade_pct, .01),
                   min_cash_buffer_pct=max(config.risk.min_cash_buffer_pct, .05),
                   max_order_notional=min(config.risk.max_order_notional or 35, 35),
                   estimated_roundtrip_cost_pct=cost_pct,
                   estimated_roundtrip_minimum_cost_usd=minimum_cost,
                   estimated_sell_tax_pct=max(config.risk.estimated_sell_tax_pct,fees.tax_rate) if fees is not None else config.risk.estimated_sell_tax_pct,
                   estimated_cost_source=fees.source if fees is not None else "unverified_planning_assumption;approval_blocked")
    configured = replace(config, risk=risk)
    selected = replace(settings, integer_quantity_enabled=True,
                       allow_additional_buy=False, daily_minimum_buy_enabled=False,
                       daily_forced_order_enabled=False, ai_order_qty_enabled=False)
    return configured, selected


def candidate_runtime(runtime: ProductionRuntime, fees: FeeSchedule | None = None) -> ProductionRuntime:
    config, settings = candidate_configuration(runtime.config, runtime.settings, fees)
    policy_path = runtime.app_dir / "pocket-policy.json"
    cash_only = policy_path.is_file() and config.mode == "live" and config.broker == "kis"
    if policy_path.is_file():
        import json
        from .pocket_policy import PocketSettings
        policy = PocketSettings.parse(json.loads(policy_path.read_text(encoding="utf-8")))
        settings=replace(settings,unattended_interval_minutes=policy.scan_interval_minutes)
        # Apply affordability before symbol selection, as well as in the final web order gate.
        config = replace(config, risk=replace(config.risk,
            max_order_notional=config.risk.max_order_notional,
            max_position_pct=min(config.risk.max_position_pct, policy.position_cap),
            max_total_exposure_pct=min(config.risk.max_total_exposure_pct or 1, policy.total_cap),
            risk_per_trade_pct=min(config.risk.risk_per_trade_pct, policy.trade_risk),
            estimated_roundtrip_cost_pct=config.risk.estimated_roundtrip_cost_pct+2*policy.slippage_pct/100))
        from .pocket_policy import BudgetRiskManager
        config=replace(config,risk=BudgetRiskManager(config.risk,policy).config)
    # Use the same strictest approved limits in planning, selection and final
    # sizing. The independent order guard still verifies them at submission.
    from .quant_data.symbol_selector import resolve_strategy, ResolvedStrategy
    from .automatic_risk import resolve_automatic_risk_limits, AutomaticRiskLimits
    resolved=resolve_strategy('live',runtime.paths)
    if isinstance(resolved,ResolvedStrategy):
        limits=resolve_automatic_risk_limits(runtime.paths,resolved,candidate_risk=config.risk)
        if isinstance(limits,AutomaticRiskLimits):
            if limits.max_total_exposure_pct is None:
                raise ValueError("candidate_total_exposure_policy_invalid")
            config=replace(config,risk=replace(config.risk,
                max_position_pct=min(config.risk.max_position_pct,limits.max_single_position_pct),
                max_total_exposure_pct=min(config.risk.max_total_exposure_pct or 1,limits.max_total_exposure_pct),
                risk_per_trade_pct=min(config.risk.risk_per_trade_pct,limits.risk_per_trade_pct),
                max_order_notional=min(config.risk.max_order_notional or 35,limits.max_order_notional)))
    if cash_only:
        # Resolve the existing strict limits first. Removing the aggregate
        # ceiling must never implicitly relax the effective single-name cap.
        prior_total = config.risk.max_total_exposure_pct
        if prior_total is None or not 0 < prior_total <= .30:
            raise ValueError("candidate_total_exposure_policy_invalid")
        config = replace(config, risk=replace(config.risk,
            max_position_pct=min(config.risk.max_position_pct, prior_total),
            max_total_exposure_pct=None, cash_only_portfolio=True))
    return replace(runtime, config=config, settings=settings)


def candidate_plan(runtime: ProductionRuntime, account: AccountSnapshot) -> JsonObject:
    fees = load_fee_schedule(runtime)
    candidate = candidate_runtime(runtime, fees)
    import json
    from .pocket_policy import PocketSettings, BudgetRiskManager
    policy_path=runtime.app_dir/'pocket-policy.json'
    policy=PocketSettings.parse(json.loads(policy_path.read_text(encoding='utf-8'))) if policy_path.is_file() else None
    manager=BudgetRiskManager(candidate.config.risk,policy) if policy else RiskManager(candidate.config.risk)
    capital=policy.capital_for(account) if policy else account.equity
    scenarios = []
    for price in (20.61, 6.0):
        before = TradeDecision("REFERENCE", "buy", 8, price, ["synthetic_signal"],
                               price * runtime.config.strategy.stop_loss_pct)
        after = replace(before, risk_per_share=price * candidate.config.strategy.stop_loss_pct)
        old_order = RiskManager(runtime.config.risk).build_order(before, account, None, price)
        new_order = manager.build_order(after, account, None, price)
        quantity = int(new_order.qty or 0) if new_order is not None else 0
        planned_cost = max(quantity * price * candidate.config.risk.estimated_roundtrip_cost_pct,
                           candidate.config.risk.estimated_roundtrip_minimum_cost_usd) + quantity * price * candidate.config.risk.estimated_sell_tax_pct if quantity else 0
        scenarios.append({"price_usd": price,
                          "before_quantity": old_order.qty if old_order is not None else 0,
                          "candidate_quantity": quantity,
                          "candidate_notional_usd": quantity * price,
                          "candidate_stop_risk_usd": quantity * (after.risk_per_share or 0),
                          "candidate_roundtrip_cost_usd": planned_cost,
                          "candidate_planned_loss_usd": quantity * (after.risk_per_share or 0) + planned_cost,
                          "input_kind": "synthetic_valid_signal;fixed_stop_only;actual_ATR_may_reduce_quantity"})
    return {"policy_id": CANDIDATE_POLICY_ID, "applied_to_current_settings": False,
            "quantity_method": "floor_strictest_cost_inclusive_integer_capacity",
            "before_quantity_method": "integer_risk_budget" if runtime.settings.integer_quantity_enabled else "fixed_quantity",
            "before_order_qty": runtime.settings.order_qty,
            "before_max_position_qty": runtime.settings.max_position_qty,
            "candidate_quantity_method": "cost_inclusive_integer_risk_budget",
            "fee_verification_method": fees.verification_method if fees is not None else "unverified",
            "account_equity_usd": account.equity, "cash_usd": account.cash,
            "buying_power_usd": account.buying_power,
            "before_single_position_cap_usd": account.equity * runtime.config.risk.max_position_pct,
            "candidate_single_position_cap_usd": capital * candidate.config.risk.max_position_pct,
            "candidate_total_exposure_cap_usd": (capital * candidate.config.risk.max_total_exposure_pct
                if candidate.config.risk.max_total_exposure_pct is not None else None),
            "candidate_risk_budget_usd": capital * candidate.config.risk.risk_per_trade_pct,
            "candidate_cash_buffer_usd": capital * candidate.config.risk.min_cash_buffer_pct,
            "candidate_max_order_usd": candidate.config.risk.max_order_notional,
            "candidate_stop_loss_pct": candidate.config.strategy.stop_loss_pct,
            "fee_confirmed": fees is not None,
            "fee_source": fees.source if fees is not None else "unverified_planning_assumption;approval_blocked",
            "fee_reviewed_at": fees.reviewed_at if fees is not None else "",
            "candidate_roundtrip_cost_pct": candidate.config.risk.estimated_roundtrip_cost_pct,
            "candidate_minimum_roundtrip_cost_usd": candidate.config.risk.estimated_roundtrip_minimum_cost_usd,
            "candidate_sell_tax_pct": candidate.config.risk.estimated_sell_tax_pct,
            "scenarios": scenarios,
            "warning": "계산 예시이며 수익 예측이나 주문 승인이 아닙니다."}
