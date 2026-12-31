"""Identify overseas ETP/ETF symbols and exclude them from automatic buys.

The live KIS account has not applied for overseas ETP trading, so automatic
buy candidates skip these symbols by default. Held-position monitoring and
sells keep the existing exit path.
"""
from __future__ import annotations

from collections.abc import Iterable

from .brokers.kis_exchange import SYMBOL_EXCHANGES
from .strategy_config import StrategyConfig

OVERSEAS_ETP_BUY_EXCLUDED = "overseas_etp_buy_excluded"

# Extra overseas ETP/ETF tickers that can appear in cash screens, default
# symbol lists, or KIS routing tables. Nasdaq directory membership already
# drops ETF=Y names; this list covers NYSE Arca / AMEX products such as SPYM.
_EXTRA_OVERSEAS_ETP = frozenset({
    "ARKK", "DIA", "EEM", "GLD", "HYG", "IBIT", "IWM", "LQD", "SLV", "SMH",
    "SOXL", "SOXS", "SOXX", "SPXU", "SQQQ", "TLT", "TQQQ", "UPRO", "VEA",
    "VTI", "VWO", "XLB", "XLI", "XLP", "XLRE", "XLU", "XLV", "XLY",
})


def _normalize(symbol: object) -> str:
    return str(symbol or "").strip().upper()


def known_overseas_etp_symbols(config: StrategyConfig | None = None) -> frozenset[str]:
    symbols = set(SYMBOL_EXCHANGES) | set(_EXTRA_OVERSEAS_ETP)
    if config is not None:
        symbols.update(_normalize(item) for item in getattr(config, "etf_core_symbols", ()) or ())
        override = getattr(config, "quant_risk_small_tier_symbols", ()) or ()
        if isinstance(override, str):
            override = override.split(",")
        symbols.update(_normalize(item) for item in override)
    symbols.discard("")
    return frozenset(symbols)


def is_overseas_etp(symbol: str, config: StrategyConfig | None = None) -> bool:
    return _normalize(symbol) in known_overseas_etp_symbols(config)


def overseas_etp_buys_allowed(config: StrategyConfig | None = None) -> bool:
    """Default off until the account is approved for overseas ETP trading."""
    if config is None:
        return False
    if bool(getattr(config, "allow_overseas_etp_buys", False)):
        return True
    # Legacy alias kept so older in-memory configs keep working.
    return bool(getattr(config, "overseas_etp_buy_enabled", False))


def overseas_etp_buy_blocked(config: StrategyConfig | None, symbol: str) -> bool:
    return (not overseas_etp_buys_allowed(config)) and is_overseas_etp(symbol, config)


def filter_overseas_etp_buy_candidates(
    symbols: Iterable[str],
    config: StrategyConfig | None = None,
) -> tuple[str, ...]:
    if overseas_etp_buys_allowed(config):
        return tuple(symbols)
    return tuple(symbol for symbol in symbols if not is_overseas_etp(symbol, config))
