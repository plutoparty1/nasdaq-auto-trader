"""Whole-share, cost-inclusive planning. Values are assumptions, never forecasts."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from .cost_model import DEFAULT_SLIPPAGE_RATE, KIS_US_ONLINE_COMMISSION_RATE, US_SEC_SELL_FEE_RATE
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite

from .models import AccountSnapshot
from .risk import RiskConfig, RiskManager


POCKET_MAX_OPEN_POSITIONS = 2


class BudgetRiskManager(RiskManager):
    """Use actual USD cash within the existing cost-inclusive risk limits."""
    def __init__(self, config: RiskConfig, settings: PocketSettings):
        self.settings = settings
        if config.cash_only_portfolio is True and config.max_total_exposure_pct is not None:
            raise ValueError("account_cash_policy_mismatch")
        total = None if config.cash_only_portfolio is True else min(
            config.max_total_exposure_pct or settings.total_cap, settings.total_cap)
        super().__init__(replace(config, integer_quantity_enabled=True, order_qty=None,
                                 allow_additional_buy=False,
                                 max_position_pct=min(config.max_position_pct, settings.position_cap),
                                 max_total_exposure_pct=total,
                                 risk_per_trade_pct=min(config.risk_per_trade_pct, settings.trade_risk),
                                 min_cash_buffer_pct=max(.10, config.min_cash_buffer_pct)))

    def build_order(self, decision, account, position, latest_price):
        if decision.action == "buy":
            if not self.settings.min_price_usd <= latest_price <= self.settings.max_price_usd:
                return None
            from .account_budget import AccountBudget
            try:
                budget = AccountBudget.from_account(account)
            except ValueError:
                return None
            capital = budget.capital_usd
            bounded = AccountSnapshot(budget.cash_usd, capital, budget.spendable_usd)
            risk = replace(self.config, max_position_pct=min(self.config.max_position_pct, self.settings.position_cap),
                           risk_per_trade_pct=min(self.config.risk_per_trade_pct, self.settings.trade_risk),
                           min_cash_buffer_pct=max(.10, self.config.min_cash_buffer_pct))
            order=RiskManager(risk).build_order(decision, bounded, position, latest_price)
            if order is None:return None
            # Broker fees and sell charges round upward to cents. Recheck the
            # exact integer quantity near a risk/cash boundary after the
            # continuous sizing calculation.
            slip=2*self.settings.slippage_pct/100
            commission=max(0,risk.estimated_roundtrip_cost_pct-slip)/2
            minimum=risk.estimated_roundtrip_minimum_cost_usd/2
            fee_inclusive_order_cap = (risk.max_order_notional if risk.cash_only_portfolio is True
                and risk.max_order_notional is not None else float("inf"))
            quantity=int(order.qty or 0)
            while quantity>0:
                notional=quantity*latest_price
                fee=cents(max(notional*commission,minimum),up=True)
                tax=cents(notional*risk.estimated_sell_tax_pct,up=True)
                costs=2*fee+tax+notional*slip
                planned=quantity*(decision.risk_per_share or 0)+costs
                if (planned<=capital*risk.risk_per_trade_pct
                    and notional+fee<=min(bounded.cash-capital*risk.min_cash_buffer_pct,
                        bounded.buying_power,capital*risk.max_position_pct,fee_inclusive_order_cap)):
                    break
                quantity-=1
            if quantity<=0 or quantity*latest_price<risk.min_order_notional:return None
            return replace(order,qty=float(quantity))
        return super().build_order(decision, account, position, latest_price)


@dataclass(frozen=True)
class PocketSettings:
    # Legacy display/research seed retained for saved configuration compatibility.
    # It does not cap or fund live orders.
    budget_krw: float = 85000
    fx_krw: float = 1400
    profile: str = "active"
    activity_mode: str = "standard"
    commission_pct: float = KIS_US_ONLINE_COMMISSION_RATE * 100
    minimum_fee_usd: float = 0
    sell_tax_pct: float = round(US_SEC_SELL_FEE_RATE * 100, 5)
    slippage_pct: float = DEFAULT_SLIPPAGE_RATE * 100
    fx_fee_pct: float = .25
    goal_krw: float = 1000
    min_price_usd: float = 5
    max_price_usd: float = 20

    @classmethod
    def parse(cls, value: dict) -> PocketSettings:
        if not isinstance(value, dict) or set(value) - set(asdict(cls())):
            raise ValueError("설정 항목을 확인해 주세요.")
        data = {**asdict(cls()), **value}
        bounds = {"budget_krw": (10000, 1000000), "fx_krw": (500, 3000),
                  "commission_pct": (0, 5), "minimum_fee_usd": (0, 20),
                  "sell_tax_pct": (0, 5), "slippage_pct": (0, 2),
                  "fx_fee_pct": (0, 5), "goal_krw": (0, 100000),
                  "min_price_usd": (5, 1000), "max_price_usd": (5, 1000)}
        for key, (low, high) in bounds.items():
            number = data[key]
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not isfinite(number) or not low <= number <= high:
                raise ValueError("예산·환율·비용은 허용 범위 안의 숫자로 입력해 주세요.")
        if data["profile"] not in ("active", "careful") or data['min_price_usd'] > data['max_price_usd']:
            raise ValueError("운용 방식을 확인해 주세요.")
        if data['activity_mode'] not in ('standard','frequent'):
            raise ValueError('activity_mode_invalid')
        return cls(**data)

    def trading_terms(self):
        return {key: value for key, value in asdict(self).items() if key != 'goal_krw'}

    @property
    def scan_interval_minutes(self):return 1 if self.activity_mode=='frequent' else 5

    @property
    def daily_attempt_limit(self):return 6 if self.activity_mode=='frequent' else 2

    @property
    def shortlist_limit(self):return 60 if self.activity_mode=='frequent' else 30

    def capital_for(self, account):
        from .account_budget import AccountBudget
        return AccountBudget.from_account(account).capital_usd

    @property
    def capital_usd(self) -> float:
        return self.budget_krw / self.fx_krw / (1 + self.fx_fee_pct / 100)

    @property
    def position_cap(self) -> float:
        return .35 if self.profile == "active" else .25

    @property
    def total_cap(self) -> float:
        return .70 if self.profile == "active" else .50

    @property
    def trade_risk(self) -> float:
        return .01 if self.profile == "active" else .0075


def cents(value: float, *, up: bool = False) -> float:
    return float(Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_CEILING if up else ROUND_FLOOR))
