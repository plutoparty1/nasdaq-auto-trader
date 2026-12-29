"""Single source of truth for KIS US equity/ETF execution cost assumptions.

Official rates verified 2026-12-29:
- KIS US overseas-stock online commission: 0.25% per side
  (https://securities.koreainvestment.com/main/bond/research/_static/TF03ca050000.jsp)
- US SEC Section 31 transaction fee (sells only): $20.60 per $1,000,000 = 0.00206%
  (SEC FY2026 Fee Rate Advisory, effective 2026-04-04; https://www.sec.gov/rules-regulations/fee-rate-advisories/2026-2)
- FINRA Trading Activity Fee (TAF, covered equity sells only, 2026-2028):
  $0.000195 per share, max $9.79 per trade
  (https://www.finra.org/rules-guidance/rule-filings/sr-finra-2024-019/fee-adjustment-schedule)
  KIS's official retail fee table lists only 0.25% commission + 0.00206% SEC fee
  (with a $0.01 minimum sell-charge floor), so include_finra_taf defaults to False
  and can be enabled explicitly when modeling direct US clearing.
- Slippage is kept as a separate configurable assumption (default 0.10% per side).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite

from .backtest_costs import BacktestCosts

KIS_US_ONLINE_COMMISSION_RATE: float = 0.0025       # 0.25% per side
US_SEC_SELL_FEE_RATE: float = 0.0000206             # 0.00206% on sells ($20.60 / $1M)
FINRA_TAF_PER_SHARE_USD: float = 0.000195           # $0.000195/share on equity sells (2026-2028)
FINRA_TAF_MAX_USD: float = 9.79                     # $9.79 max per trade
DEFAULT_SLIPPAGE_RATE: float = 0.001                # 0.10% per side (configurable separately)
DEFAULT_MINIMUM_COMMISSION_USD: float = 0.0         # KIS online US equities: no fixed minimum
DEFAULT_SELL_CHARGE_FLOOR_USD: float = 0.01         # KIS minimum $0.01 settlement floor on sell fees


def _round_cents(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True, slots=True)
class CostAssumptions:
    """Unified execution cost model shared by entry filter, sizing, backtests, and P&L."""

    commission_rate: float = KIS_US_ONLINE_COMMISSION_RATE
    sec_sell_fee_rate: float = US_SEC_SELL_FEE_RATE
    finra_taf_per_share_usd: float = FINRA_TAF_PER_SHARE_USD
    finra_taf_max_usd: float = FINRA_TAF_MAX_USD
    include_finra_taf: bool = False
    slippage_rate: float = DEFAULT_SLIPPAGE_RATE
    minimum_commission_usd: float = DEFAULT_MINIMUM_COMMISSION_USD
    sell_charge_floor_usd: float = DEFAULT_SELL_CHARGE_FLOOR_USD

    def __post_init__(self) -> None:
        for name in (
            "commission_rate",
            "sec_sell_fee_rate",
            "finra_taf_per_share_usd",
            "finra_taf_max_usd",
            "slippage_rate",
            "minimum_commission_usd",
            "sell_charge_floor_usd",
        ):
            val = getattr(self, name)
            if not isfinite(val) or val < 0:
                raise ValueError(f"{name} must be finite and nonnegative")

    def one_way_fee_rate(self, side: str = "buy") -> float:
        if side.lower() == "sell":
            return self.commission_rate + self.sec_sell_fee_rate
        return self.commission_rate

    def round_trip_fee_rate(self) -> float:
        """Commission (buy + sell) + SEC sell fee, excluding slippage."""
        return (2.0 * self.commission_rate) + self.sec_sell_fee_rate

    def round_trip_total_rate(self) -> float:
        """All-in round-trip rate: fees + 2x one-way slippage."""
        return self.round_trip_fee_rate() + (2.0 * self.slippage_rate)

    def estimate_trade_fee(self, side: str, notional_usd: float, qty: float = 0.0) -> float:
        """Estimate broker + regulatory fee in USD for a single buy or sell fill."""
        if not isfinite(notional_usd) or notional_usd <= 0:
            return 0.0
        comm = max(notional_usd * self.commission_rate, self.minimum_commission_usd)
        total = _round_cents(comm)
        if side.lower() == "sell":
            sec = notional_usd * self.sec_sell_fee_rate
            taf = 0.0
            if self.include_finra_taf and isfinite(qty) and qty > 0:
                taf = min(qty * self.finra_taf_per_share_usd, self.finra_taf_max_usd)
            reg = max(sec + taf, self.sell_charge_floor_usd) if (sec + taf > 0 or self.sell_charge_floor_usd > 0) else 0.0
            total = _round_cents(total + _round_cents(reg))
        return total

    def to_backtest_costs(self, *, spread_bps: float = 0.0, quantity_step: float = 1.0) -> BacktestCosts:
        """Build BacktestCosts using this unified model (averaging sell SEC fee across sides)."""
        effective_one_way_comm = self.commission_rate + (self.sec_sell_fee_rate / 2.0)
        return BacktestCosts(
            commission_pct=effective_one_way_comm,
            minimum_commission=self.minimum_commission_usd,
            spread_bps=spread_bps,
            slippage_bps=self.slippage_rate * 10_000.0,
            quantity_step=quantity_step,
        )


DEFAULT_COST_ASSUMPTIONS = CostAssumptions()
