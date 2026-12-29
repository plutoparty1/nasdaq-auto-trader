"""Configurable defaults for the three-pillar risk and cost upgrade."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from nasdaq_auto_trader.cost_model import (
    DEFAULT_SLIPPAGE_RATE,
    KIS_US_ONLINE_COMMISSION_RATE,
    US_SEC_SELL_FEE_RATE,
)

# Unified KIS US online commission (0.25% per side) + SEC sell fee (0.00206%)
# + separate configurable slippage (default 0.10% per side).
DEFAULT_COMMISSION_RATE = KIS_US_ONLINE_COMMISSION_RATE
DEFAULT_SEC_SELL_FEE_RATE = US_SEC_SELL_FEE_RATE
DEFAULT_MIN_COST_MULTIPLE = 3.0
DEFAULT_RISK_CAP_PCT = 0.0125
HARD_MAX_RISK_CAP_PCT = 0.015
HARD_MIN_RISK_CAP_PCT = 0.010
DEFAULT_MAX_POSITION_WEIGHT = 0.10
DEFAULT_TOP_K = 8
DEFAULT_ADV_WINDOW = 20
DEFAULT_ATR_PERIOD = 14
DEFAULT_MIN_ADV_DOLLAR = 1_000_000.0
DEFAULT_MIN_RELATIVE_VOLUME = 0.80
DEFAULT_MIN_ATR_PCT = 0.012
DEFAULT_MAX_ATR_PCT = 0.070


@dataclass(frozen=True, slots=True)
class QuantRiskConfig:
    """All rates are fractions of price or equity, never percents."""

    enabled: bool = False
    commission_rate: float = DEFAULT_COMMISSION_RATE
    slippage_rate: float = DEFAULT_SLIPPAGE_RATE
    sec_sell_fee_rate: float = DEFAULT_SEC_SELL_FEE_RATE
    min_cost_multiple: float = DEFAULT_MIN_COST_MULTIPLE
    risk_cap_pct: float = DEFAULT_RISK_CAP_PCT
    max_position_weight: float = DEFAULT_MAX_POSITION_WEIGHT
    top_k: int = DEFAULT_TOP_K
    adv_window: int = DEFAULT_ADV_WINDOW
    atr_period: int = DEFAULT_ATR_PERIOD
    min_adv_dollar: float = DEFAULT_MIN_ADV_DOLLAR
    min_relative_volume: float = DEFAULT_MIN_RELATIVE_VOLUME
    min_atr_pct: float = DEFAULT_MIN_ATR_PCT
    max_atr_pct: float = DEFAULT_MAX_ATR_PCT
    require_bull_bear: bool = True

    def __post_init__(self) -> None:
        rates = (
            self.commission_rate,
            self.slippage_rate,
            self.min_cost_multiple,
            self.risk_cap_pct,
            self.max_position_weight,
            self.min_adv_dollar,
            self.min_relative_volume,
            self.min_atr_pct,
            self.max_atr_pct,
        )
        if any(not isfinite(value) or value < 0 for value in rates):
            raise ValueError("quant_risk_config_invalid")
        if self.commission_rate >= 1 or self.slippage_rate >= 1:
            raise ValueError("quant_risk_cost_rate_invalid")
        if not HARD_MIN_RISK_CAP_PCT <= self.risk_cap_pct <= HARD_MAX_RISK_CAP_PCT:
            raise ValueError("quant_risk_cap_out_of_band")
        if not 0 < self.max_position_weight <= 1:
            raise ValueError("quant_risk_position_weight_invalid")
        if self.top_k < 1 or self.adv_window < 2 or self.atr_period < 2:
            raise ValueError("quant_risk_window_invalid")
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("quant_risk_atr_band_invalid")
        if self.min_cost_multiple < 1:
            raise ValueError("quant_risk_cost_multiple_invalid")
