from dataclasses import replace
from math import isfinite

from .models import TradeDecision
from .models import Bar
from .strategy_config import StrategyConfig
from .strategy_stop_risk import planned_stop_distance


def price_entry_decision(
    decision: TradeDecision, ask: float | None, stop_loss_pct: float,
    *, bars: list[Bar] | None = None, strategy_config: StrategyConfig | None = None,
) -> TradeDecision:
    if decision.action != "buy" or ask is None:
        return decision
    if not isfinite(ask) or ask <= 0:
        return replace(decision, action="hold", reasons=["entry_quote_unavailable"])
    if bars is not None and strategy_config is not None:
        distance=planned_stop_distance(replace(strategy_config,stop_loss_pct=stop_loss_pct),bars,ask)
        if distance is None:
            return replace(decision,action='hold',reasons=['entry_risk_unavailable'])
        return replace(decision,latest_price=ask,risk_per_share=distance)
    return replace(
        decision, latest_price=ask,
        risk_per_share=max(decision.risk_per_share or 0, ask * stop_loss_pct),
    )
