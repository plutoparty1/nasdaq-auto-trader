"""Industry-standard cost, sizing, and universe filters for pocket entries.

The three pillars are reject-only: they can block or shrink a proposed buy,
never create an order, loosen a live-order guard, or submit to a broker.
"""

from .account_tier import (
    is_small_tier_equity,
    is_small_tier_etf,
    size_small_tier_etf,
    small_tier_symbols,
    uses_cash_fee_etf_sizing,
)
from .atr_trail import chandelier_stop, chandelier_stop_from_bars
from .config import QuantRiskConfig
from .cost_edge import CostEdgeDecision, evaluate_cost_edge, round_trip_cost_pct
from .pipeline import EntryPipelineDecision, evaluate_entry_pipeline, filter_universe_for_verification
from .position_sizing import SizeDecision, size_integer_position
from .regime import market_regime_allows_entry, stock_trend_allows_entry
from .universe_filter import UniverseFilterResult, filter_top_candidates

__all__ = [
    "CostEdgeDecision",
    "EntryPipelineDecision",
    "QuantRiskConfig",
    "SizeDecision",
    "UniverseFilterResult",
    "chandelier_stop",
    "chandelier_stop_from_bars",
    "evaluate_cost_edge",
    "evaluate_entry_pipeline",
    "filter_top_candidates",
    "filter_universe_for_verification",
    "is_small_tier_equity",
    "is_small_tier_etf",
    "market_regime_allows_entry",
    "round_trip_cost_pct",
    "size_integer_position",
    "size_small_tier_etf",
    "small_tier_symbols",
    "stock_trend_allows_entry",
    "uses_cash_fee_etf_sizing",
]
