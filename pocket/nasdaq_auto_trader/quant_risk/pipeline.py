"""Universe top-K, Bull vs Bear, cost-to-edge, then integer risk-cap sizing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from nasdaq_auto_trader.ai_agent_lens.debate import DebateResult, verify_setup
from nasdaq_auto_trader.ai_agent_lens.packet import AiAgentLens, LensConfig, LensDataError
from nasdaq_auto_trader.etf_core_mode import etf_core_enabled, is_core_symbol
from nasdaq_auto_trader.quant_risk.account_tier import is_small_tier_etf
from nasdaq_auto_trader.models import Bar
from nasdaq_auto_trader.cost_model import DEFAULT_SLIPPAGE_RATE, KIS_US_ONLINE_COMMISSION_RATE, US_SEC_SELL_FEE_RATE
from nasdaq_auto_trader.strategy_config import StrategyConfig

from .config import QuantRiskConfig
from .cost_edge import CostEdgeDecision, evaluate_cost_edge
from .position_sizing import SizeDecision, size_integer_position
from .universe_filter import UniverseFilterResult, filter_top_candidates


REASON_CORE_BYPASS = "etf_core_bypass"
REASON_LENS_UNAVAILABLE = "bull_bear_packet_unavailable"
REASON_LENS_VETO = "bull_bear_veto"
REASON_NOT_IN_TOP_K = "universe_not_in_top_k"


@dataclass(frozen=True, slots=True)
class EntryPipelineDecision:
    allowed: bool
    reason: str
    symbol: str
    universe_rank: int | None = None
    debate_verdict: str | None = None
    debate_reasons: tuple[str, ...] = ()
    cost_edge: CostEdgeDecision | None = None
    size: SizeDecision | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


def config_from_strategy(strategy: StrategyConfig) -> QuantRiskConfig:
    return QuantRiskConfig(
        enabled=bool(getattr(strategy, "quant_risk_upgrade_enabled", False)),
        commission_rate=float(getattr(strategy, "quant_risk_commission_rate", KIS_US_ONLINE_COMMISSION_RATE)),
        slippage_rate=float(getattr(strategy, "quant_risk_slippage_rate", DEFAULT_SLIPPAGE_RATE)),
        sec_sell_fee_rate=float(getattr(strategy, "quant_risk_sec_sell_fee_rate", US_SEC_SELL_FEE_RATE)),
        min_cost_multiple=float(getattr(strategy, "quant_risk_min_cost_multiple", 3.0)),
        risk_cap_pct=float(getattr(strategy, "quant_risk_cap_pct", 0.0125)),
        max_position_weight=float(getattr(strategy, "quant_risk_max_position_weight", 0.10)),
        top_k=int(getattr(strategy, "quant_risk_top_k", 8)),
        min_adv_dollar=float(getattr(strategy, "quant_risk_min_adv_dollar", 1_000_000.0)),
        min_relative_volume=float(getattr(strategy, "quant_risk_min_relative_volume", 0.80)),
        min_atr_pct=float(getattr(strategy, "quant_risk_min_atr_pct", 0.012)),
        max_atr_pct=float(getattr(strategy, "quant_risk_max_atr_pct", 0.070)),
        require_bull_bear=bool(getattr(strategy, "quant_risk_require_bull_bear", True)),
    )


def filter_universe_for_verification(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    strategy: StrategyConfig,
) -> UniverseFilterResult | None:
    """Return the causal top-K screen, or None when the upgrade is off or core mode is on."""

    if etf_core_enabled(strategy):
        return None
    cfg = config_from_strategy(strategy)
    if not cfg.enabled:
        return None
    histories = {symbol: list(bars) for symbol, bars in bars_by_symbol.items()}
    return filter_top_candidates(histories, cfg)


def bull_bear_verdict(
    bars: Sequence[Bar],
    packet: dict[str, Any] | None = None,
) -> tuple[DebateResult | None, str]:
    """Run the existing closed-bar Bull vs Bear verifier on the supplied history."""

    if packet is None:
        if len(bars) < 200:
            return None, REASON_LENS_UNAVAILABLE
        try:
            packets = AiAgentLens(LensConfig(chart_timeframe="D")).packets(list(bars))
        except (LensDataError, ValueError, TypeError):
            return None, REASON_LENS_UNAVAILABLE
        if not packets:
            return None, REASON_LENS_UNAVAILABLE
        packet = packets[-1]
    try:
        debate = verify_setup(packet)
    except Exception:
        return None, REASON_LENS_UNAVAILABLE
    if debate.verdict == "VETO":
        return debate, REASON_LENS_VETO
    return debate, ""


def evaluate_entry_pipeline(
    *,
    symbol: str,
    bars: list[Bar],
    price: float,
    equity: float,
    cash: float,
    stop_distance: float,
    strategy: StrategyConfig,
    universe: UniverseFilterResult | None = None,
    buying_power: float | None = None,
) -> EntryPipelineDecision:
    """Reject-only gate used after a technical buy signal and before any order."""

    if is_core_symbol(strategy, symbol) or is_small_tier_etf(strategy, symbol):
        return EntryPipelineDecision(True, REASON_CORE_BYPASS, symbol)
    cfg = config_from_strategy(strategy)
    if not cfg.enabled:
        return EntryPipelineDecision(True, "", symbol)

    rank = None
    if universe is not None:
        if symbol not in universe.selected:
            rejected = next((item.reason for item in universe.rejected if item.symbol == symbol), REASON_NOT_IN_TOP_K)
            return EntryPipelineDecision(False, rejected or REASON_NOT_IN_TOP_K, symbol)
        rank = universe.selected.index(symbol) + 1

    debate = None
    if cfg.require_bull_bear:
        debate, lens_reason = bull_bear_verdict(bars)
        if lens_reason:
            return EntryPipelineDecision(
                False,
                lens_reason,
                symbol,
                universe_rank=rank,
                debate_verdict=None if debate is None else debate.verdict,
                debate_reasons=() if debate is None else debate.reasons,
            )

    cost = evaluate_cost_edge(
        bars,
        price,
        take_profit_pct=strategy.take_profit_pct,
        atr_take_profit_multiplier=strategy.atr_take_profit_multiplier,
        config=cfg,
    )
    if not cost.allowed:
        return EntryPipelineDecision(
            False,
            cost.reason,
            symbol,
            universe_rank=rank,
            debate_verdict=None if debate is None else debate.verdict,
            debate_reasons=() if debate is None else debate.reasons,
            cost_edge=cost,
        )

    size = size_integer_position(
        equity=equity,
        cash=cash,
        price=price,
        stop_distance=stop_distance,
        config=cfg,
        buying_power=buying_power,
    )
    if debate is not None and debate.verdict == "REDUCE_SIZE" and size.allowed:
        reduced = max(size.quantity // 2, 0)
        if reduced < 1:
            size = SizeDecision(
                False, "bull_bear_reduce_below_one_share", 0, 0.0,
                size.risk_budget_usd, size.risk_per_share_usd, 0.0, size.max_allocation_usd,
            )
        else:
            size = SizeDecision(
                True, "", reduced, reduced * size.risk_per_share_usd, size.risk_budget_usd,
                size.risk_per_share_usd, reduced * price, size.max_allocation_usd,
            )
    if not size.allowed:
        return EntryPipelineDecision(
            False,
            size.reason,
            symbol,
            universe_rank=rank,
            debate_verdict=None if debate is None else debate.verdict,
            debate_reasons=() if debate is None else debate.reasons,
            cost_edge=cost,
            size=size,
        )
    return EntryPipelineDecision(
        True,
        "",
        symbol,
        universe_rank=rank,
        debate_verdict=None if debate is None else debate.verdict,
        debate_reasons=() if debate is None else debate.reasons,
        cost_edge=cost,
        size=size,
        evidence={"closed_bars_only": True, "look_ahead": False},
    )
