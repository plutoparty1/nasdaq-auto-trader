from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime

from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.automatic_entry_eligibility import EntryEligibilityContext
from nasdaq_auto_trader.automatic_risk import (
    AutomaticRiskBlock,
    AutomaticRiskLimits,
    resolve_automatic_risk_limits,
)
from nasdaq_auto_trader.automatic_selection_data import (
    BatchQuoteMarketData,
    BestQuoteMarketData,
    KISLiquidityMarketData,
    SelectionMarketData,
    _first_number,
    _load_bars,
    _load_quotes,
    _parsed_quotes,
    _price_bar,
    _quote_prices,
    load_entry_market_data,
)
from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.etf_core_mode import etf_core_enabled
from nasdaq_auto_trader.overseas_etp import (
    filter_overseas_etp_buy_candidates,
    overseas_etp_buys_allowed,
)
from nasdaq_auto_trader.models import Bar
from nasdaq_auto_trader.quant_data.market_quality import filter_tradeable_symbols
from nasdaq_auto_trader.quant_data.symbol_selector import (
    SelectionReport,
    StrategyResolutionBlock,
    blocked_selection_report,
    blocked_selection_report_without_snapshot,
    resolve_strategy,
    select_symbols,
)
from nasdaq_auto_trader.quant_data.universe_snapshot import (
    UniverseSnapshotError,
    UniverseSymbol,
    load_default_universe,
    universe_freshness,
)

__all__ = [
    "AutomaticSelectionRequest",
    "AutomaticSelectionResult",
    "BatchQuoteMarketData",
    "BestQuoteMarketData",
    "EntryEligibilityContext",
    "KISLiquidityMarketData",
    "SelectionMarketData",
    "_first_number",
    "_load_bars",
    "_load_quotes",
    "_parsed_quotes",
    "_price_bar",
    "_quote_prices",
    "prepare_automatic_selection",
]


@dataclass(frozen=True, slots=True)
class AutomaticSelectionResult:
    report: SelectionReport
    bars_by_symbol: dict[str, list[Bar]]
    risk_limits: AutomaticRiskLimits | None = None
    quotes_by_symbol: dict[str, tuple[float, float]] = field(default_factory=dict)
    daily_loss_breached: bool = False


@dataclass(frozen=True, slots=True)
class AutomaticSelectionRequest:
    config: AppConfig
    market_data: SelectionMarketData
    paths: StrategyArtifactPaths
    now: datetime
    entry_context: EntryEligibilityContext | None = None
    fallback_limit: int = 1
    completed_bars_only: bool = False
    shortlist_limit: int = 30


def prepare_automatic_selection(
    request: AutomaticSelectionRequest,
) -> AutomaticSelectionResult:
    config = request.config
    market_data = request.market_data
    paths = request.paths
    now = request.now
    try:
        snapshot = load_default_universe()
    except UniverseSnapshotError as exc:
        return AutomaticSelectionResult(
            blocked_selection_report_without_snapshot(exc.reason),
            {},
        )
    freshness = universe_freshness(snapshot, config.mode, now.date())
    if freshness.blocked_reason:
        report = blocked_selection_report(snapshot, freshness.blocked_reason)
        return AutomaticSelectionResult(report, {})
    resolution = resolve_strategy(config.mode, paths)
    if isinstance(resolution, StrategyResolutionBlock):
        report = blocked_selection_report(
            snapshot,
            resolution.reason,
            warnings=freshness.warnings,
        )
        return AutomaticSelectionResult(report, {})
    risk_limits = resolve_automatic_risk_limits(paths, resolution, candidate_risk=config.risk)
    if isinstance(risk_limits, AutomaticRiskBlock):
        report = blocked_selection_report(
            snapshot,
            risk_limits.reason,
            resolution,
            freshness.warnings,
        )
        return AutomaticSelectionResult(report, {})
    etp_buys_allowed = overseas_etp_buys_allowed(config.strategy)
    if request.entry_context is not None and etf_core_enabled(config.strategy) and etp_buys_allowed:
        from nasdaq_auto_trader.etf_core_selection import prepare_core_selection
        return prepare_core_selection(request, snapshot, resolution, risk_limits, freshness.warnings)
    if request.entry_context is not None:
        from nasdaq_auto_trader.quant_risk.account_tier import is_small_tier_equity
        if (
            etp_buys_allowed
            and is_small_tier_equity(config.strategy, request.entry_context.account.equity)
        ):
            from nasdaq_auto_trader.quant_risk.small_tier_selection import prepare_small_tier_selection
            return prepare_small_tier_selection(request, snapshot, resolution, risk_limits, freshness.warnings)
    daily_minimum_due = bool(
        request.entry_context is not None and request.entry_context.daily_minimum_due
    )
    data_warnings: tuple[str, ...] = ()
    cash_first = bool(request.entry_context is not None
                      and snapshot.universe_id == "nasdaq_all"
                      and callable(getattr(market_data, "cash_price_screen", None)))
    try:
        symbols = (
            sorted(item.symbol for item in snapshot.symbols)
            if request.entry_context is not None
            else _shortlist_symbols(config, market_data, snapshot.symbols,request.shortlist_limit)
        )
        if snapshot.universe_id == "nasdaq_all" and not cash_first:
            if not isinstance(market_data, KISLiquidityMarketData):
                raise BrokerRequestError("nasdaq_all_liquidity_provider_required")
            symbols = _shortlist_symbols(config, market_data, snapshot.symbols,request.shortlist_limit)
        if cash_first:
            from .cash_first_selection import prepare_cash_first_data
            entry_data = prepare_cash_first_data(request, snapshot, risk_limits)
            legacy_bars, quotes = entry_data.bars_by_symbol, entry_data.quotes_by_symbol
            data_warnings = entry_data.warnings
        elif request.entry_context is None:
            legacy_bars = _load_bars(request, symbols)
            quotes = _load_quotes(request, symbols)
        else:
            entry_data = load_entry_market_data(request, symbols)
            legacy_bars = entry_data.bars_by_symbol
            quotes = entry_data.quotes_by_symbol
            data_warnings = entry_data.warnings
    except BrokerRequestError as exc:
        if cash_first:
            market_data.cash_universe_report = {
                "method": "cash_first", "screen_complete": False, "rows": [],
                "error": str(exc), "evaluated_at": now.isoformat(),
            }
            market_data.save_cash_report()
        report = blocked_selection_report(
            snapshot,
            str(exc),
            resolution,
            freshness.warnings,
        )
        return AutomaticSelectionResult(report, {})
    price_bars = {
        symbol: [_price_bar(item) for item in bars]
        for symbol, bars in legacy_bars.items()
    }
    for symbol, (bid, ask) in quotes.items():
        bars = price_bars.get(symbol)
        if bars:
            bars[-1] = replace(bars[-1], bid=bid, ask=ask)
    quality = filter_tradeable_symbols(
        price_bars,
        now=now,
        quotes_required=config.mode != "dry_run",
    )
    ranked_quality = sorted(
        quality.symbols,
        key=lambda symbol: (
            -(price_bars[symbol][-1].close * price_bars[symbol][-1].volume),
            symbol,
        ),
    )
    if request.entry_context is None:
        ranked_quality = ranked_quality[:30]
    from nasdaq_auto_trader.quant_risk.pipeline import filter_universe_for_verification
    universe_screen = filter_universe_for_verification(
        {symbol: legacy_bars[symbol] for symbol in ranked_quality if symbol in legacy_bars},
        config.strategy,
    )
    if universe_screen is not None:
        allowed = set(universe_screen.selected)
        ranked_quality = [symbol for symbol in universe_screen.selected if symbol in allowed]
        data_warnings = (
            *data_warnings,
            *(f"universe_reject:{item.symbol}:{item.reason}" for item in universe_screen.rejected),
            *(
                f"universe_outside_top_k:{item.symbol}"
                for item in universe_screen.ranked
                if item.symbol not in allowed
            ),
        )
    selected_bars = {symbol: price_bars[symbol] for symbol in ranked_quality}
    eligible_symbols = None
    daily_loss_breached = False
    warnings = (*freshness.warnings, *data_warnings)
    if request.entry_context is not None:
        context = replace(
            request.entry_context,
            entry_prices={symbol: quote[1] for symbol, quote in quotes.items()},
            entry_quotes=quotes,
        )
        eligibility = context.evaluate(
            config, {symbol: legacy_bars[symbol] for symbol in ranked_quality},
            risk_limits, now,
        )
        eligible_symbols = eligibility.eligible_symbols
        daily_loss_breached = eligibility.daily_loss_breached
        warnings = (*warnings, *eligibility.warnings)
    report = select_symbols(
        snapshot,
        resolution,
        selected_bars,
        warnings,
        eligible_symbols=eligible_symbols,
        daily_minimum_due=daily_minimum_due,
        selection_limit=request.fallback_limit,
    )
    kept = filter_overseas_etp_buy_candidates(report.selected_symbols, config.strategy)
    dropped = tuple(symbol for symbol in report.selected_symbols if symbol not in kept)
    if dropped:
        report = replace(
            report,
            selected_symbols=kept,
            ranked=tuple(item for item in report.ranked if item.symbol in kept),
            status="selected" if kept else "no_trade",
            warnings=(*report.warnings, *(f"overseas_etp_buy_excluded:{symbol}" for symbol in dropped)),
            blocked_reasons=report.blocked_reasons if kept else (
                *report.blocked_reasons, "overseas_etp_buy_excluded"
            ),
        )
    if cash_first:
        if not selected_bars:
            capacity_reasons = market_data.cash_universe_report.get("entry_capacity_reasons", ())
            report = replace(report, status="no_trade",
                blocked_reasons=tuple(capacity_reasons) or ("entry_eligibility_no_candidates",))
        from .cash_first_selection import finish_cash_first_report
        finish_cash_first_report(request, quality, eligibility, report)
    return AutomaticSelectionResult(
        report,
        {symbol: legacy_bars[symbol] for symbol in ranked_quality},
        risk_limits,
        {symbol: quotes[symbol] for symbol in ranked_quality if symbol in quotes},
        daily_loss_breached,
    )


def _shortlist_symbols(
    config: AppConfig,
    market_data: SelectionMarketData,
    universe_symbols: tuple[UniverseSymbol, ...],
    limit: int = 30,
) -> list[str]:
    members = {item.symbol for item in universe_symbols}
    if config.broker == "kis" and isinstance(market_data, KISLiquidityMarketData):
        return list(market_data.get_liquid_overseas_symbols(members, limit))
    return sorted(members)
