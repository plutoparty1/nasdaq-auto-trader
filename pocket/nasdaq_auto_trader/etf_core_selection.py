"""Automatic selection for the low-turnover ETF core mode.

When ETF core mode is on, the automatic (scanner) path evaluates only the
etf_core_symbols whitelist instead of the small-cap universe screen. Universe
freshness, strategy resolution and learned risk-limit resolution are checked
before this runs, and the same entry eligibility (settings, daily loss, order
count, learned limits) decides whether the ETF is selected.
"""
from __future__ import annotations

from dataclasses import replace

from .automatic_selection_data import _price_bar, load_entry_market_data
from .etf_core_mode import core_symbols
from .quant_data.market_quality import filter_tradeable_symbols
from .quant_data.symbol_selector import RankedSymbol, SelectionReport

SELECTION_WARNING = "etf_core_mode_selection"


def prepare_core_selection(request, snapshot, resolution, risk_limits, freshness_warnings):
    from .automatic_selection import AutomaticSelectionResult

    config, now = request.config, request.now
    symbols = sorted(core_symbols(config.strategy))
    entry_data = load_entry_market_data(request, symbols)
    legacy_bars, quotes = entry_data.bars_by_symbol, entry_data.quotes_by_symbol
    price_bars = {symbol: [_price_bar(item) for item in bars] for symbol, bars in legacy_bars.items()}
    for symbol, (bid, ask) in quotes.items():
        bars = price_bars.get(symbol)
        if bars:
            bars[-1] = replace(bars[-1], bid=bid, ask=ask)
    quality = filter_tradeable_symbols(price_bars, now=now, quotes_required=config.mode != "dry_run")
    ranked_symbols = sorted(quality.symbols)
    context = replace(
        request.entry_context,
        entry_prices={symbol: quote[1] for symbol, quote in quotes.items()},
        entry_quotes=quotes,
    )
    eligibility = context.evaluate(
        config, {symbol: legacy_bars[symbol] for symbol in ranked_symbols}, risk_limits, now,
    )
    selected = tuple(symbol for symbol in ranked_symbols if symbol in eligibility.eligible_symbols)
    dropped = tuple(f"etf_core_market_quality:{symbol}" for symbol in symbols
                    if symbol in legacy_bars and symbol not in quality.symbols)
    report = SelectionReport(
        status="selected" if selected else "no_trade",
        universe_id=snapshot.universe_id,
        universe_effective_date=snapshot.effective_date.isoformat(),
        strategy_id=resolution.spec.strategy_id,
        strategy_version=resolution.spec.version,
        strategy_digest=resolution.spec_digest,
        shortlist_count=len(ranked_symbols),
        ranked=tuple(RankedSymbol(symbol, 1.0, 1.0, ("etf_core_entry",)) for symbol in selected),
        selected_symbols=selected,
        warnings=(*freshness_warnings, SELECTION_WARNING, *entry_data.warnings, *dropped,
                  *eligibility.warnings),
        blocked_reasons=() if selected else ("entry_eligibility_no_candidates",),
        universe_version=snapshot.checksum,
    )
    return AutomaticSelectionResult(
        report,
        {symbol: legacy_bars[symbol] for symbol in ranked_symbols},
        risk_limits,
        {symbol: quotes[symbol] for symbol in ranked_symbols if symbol in quotes},
        eligibility.daily_loss_breached,
    )
