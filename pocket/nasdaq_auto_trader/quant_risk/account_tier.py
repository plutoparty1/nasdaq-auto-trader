"""Account-tier routing for integer-share small accounts.

Standard tier keeps the single-stock quant-risk path. Small tier routes to a
low-unit-price liquid ETF hold so a $135-$500 cash account can buy whole shares
without leverage. The 1.25% single-stock risk cap cannot admit even one share
of those ETFs at a 7% stop, so small-tier ETF entries use the existing cash+fee
whole-share path and a wide catastrophe stop.
"""

from __future__ import annotations

from math import floor, isfinite

from nasdaq_auto_trader.cost_model import KIS_US_ONLINE_COMMISSION_RATE
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.strategy_config import StrategyConfig


SMALL_TIER_MAX_EQUITY = 2_000.0
# Verified 2024-2026 unit prices: SCHB/SCHG/SCHD stay near $20-$37, SPYM/XLF/XLE
# near $38-$92. XLK's median (~$127) does not fit a $135 cash account.
SMALL_TIER_ETF_UNIVERSE = ("SCHB", "SCHG", "SCHD", "SPYM", "XLF", "XLE")
SMALL_TIER_PRIMARY = "SCHB"
CATASTROPHE_STOP_PCT = 0.25
CASH_BUFFER_PCT = 0.02
ONE_WAY_FEE = KIS_US_ONLINE_COMMISSION_RATE


def small_tier_enabled(config: StrategyConfig) -> bool:
    return bool(getattr(config, "quant_risk_upgrade_enabled", False)) and bool(
        getattr(config, "quant_risk_small_account_tier_enabled", False)
    )


def small_tier_max_equity(config: StrategyConfig) -> float:
    value = float(getattr(config, "quant_risk_small_account_equity_usd", SMALL_TIER_MAX_EQUITY))
    return value if isfinite(value) and value > 0 else SMALL_TIER_MAX_EQUITY


def is_small_tier_equity(config: StrategyConfig, equity: float) -> bool:
    return small_tier_enabled(config) and isfinite(equity) and 0 < equity < small_tier_max_equity(config)


def small_tier_symbols(config: StrategyConfig | None = None) -> frozenset[str]:
    raw = SMALL_TIER_ETF_UNIVERSE
    if config is not None:
        override = getattr(config, "quant_risk_small_tier_symbols", None)
        if override:
            raw = override
    if isinstance(raw, str):
        raw = tuple(part.strip() for part in raw.split(","))
    return frozenset(str(item).strip().upper() for item in raw if str(item).strip())


def is_small_tier_etf(config: StrategyConfig, symbol: str) -> bool:
    return small_tier_enabled(config) and symbol.strip().upper() in small_tier_symbols(config)


def uses_cash_fee_etf_sizing(config: StrategyConfig, symbol: str) -> bool:
    from nasdaq_auto_trader.etf_core_mode import is_core_symbol

    return is_core_symbol(config, symbol) or is_small_tier_etf(config, symbol)


def holds_small_tier_etf(config: StrategyConfig, symbol: str) -> bool:
    return is_small_tier_etf(config, symbol)


def affordable_whole_shares(price: float, cash: float, fee_rate: float = ONE_WAY_FEE) -> int:
    if not all(isfinite(value) for value in (price, cash, fee_rate)) or price <= 0 or cash <= 0 or fee_rate < 0:
        return 0
    return max(int(floor(cash / (price * (1.0 + fee_rate)))), 0)


def size_small_tier_etf(
    *,
    price: float,
    cash: float,
    equity: float,
    fee_rate: float = ONE_WAY_FEE,
    cash_buffer_pct: float = CASH_BUFFER_PCT,
) -> int:
    """Whole shares from cash+fee. Never rounds up and never uses leverage."""

    if not all(isfinite(value) for value in (price, cash, equity, fee_rate, cash_buffer_pct)):
        return 0
    if price <= 0 or cash <= 0 or equity <= 0 or not 0 <= cash_buffer_pct < 1:
        return 0
    spendable = cash
    reserved = equity * cash_buffer_pct
    available = spendable - reserved
    qty = affordable_whole_shares(price, available, fee_rate)
    if qty < 1 and affordable_whole_shares(price, spendable, fee_rate) >= 1:
        qty = 1
    if qty < 1 or qty * price * (1.0 + fee_rate) > spendable + 1e-12:
        return 0
    return qty


def chandelier_exits_enabled(config: StrategyConfig) -> bool:
    return bool(getattr(config, "quant_risk_upgrade_enabled", False)) and bool(
        getattr(config, "quant_risk_chandelier_exit_enabled", False)
    )


def small_tier_decision(
    config: StrategyConfig, symbol: str, latest_price: float, position: Position | None
) -> TradeDecision | None:
    """Hold or buy a small-tier ETF; None keeps the single-stock path."""

    if not is_small_tier_etf(config, symbol):
        return None
    held = position is not None and isfinite(position.qty) and position.qty > 0
    if held:
        return TradeDecision(symbol, "hold", 0, latest_price, ["small_tier_etf_hold"])
    return TradeDecision(
        symbol, "buy", config.buy_score, latest_price, ["small_tier_etf_entry"],
        latest_price * CATASTROPHE_STOP_PCT,
    )


def small_tier_protective_exit(
    config: StrategyConfig, symbol: str, position: Position, latest_price: float
) -> TradeDecision | None:
    if not holds_small_tier_etf(config, symbol):
        return None
    if latest_price <= position.avg_entry_price * (1.0 - CATASTROPHE_STOP_PCT):
        return TradeDecision(symbol, "sell", 99, latest_price, ["small_tier_catastrophe_stop"])
    return None


def low_turnover_etf_entry(config: StrategyConfig, symbol: str, decision: TradeDecision) -> bool:
    return decision.action == "buy" and uses_cash_fee_etf_sizing(config, symbol)


def low_turnover_buy_order(
    config: StrategyConfig,
    decision: TradeDecision,
    account: AccountSnapshot,
    position: Position | None,
) -> OrderRequest | None:
    from nasdaq_auto_trader.etf_core_mode import core_buy_order, is_core_entry

    if is_core_entry(config, decision.symbol, decision):
        return core_buy_order(config, decision, account, position)
    if not low_turnover_etf_entry(config, decision.symbol, decision):
        return None
    if position is not None and isfinite(position.qty) and position.qty > 0:
        return None
    price = decision.latest_price
    qty = size_small_tier_etf(
        price=price,
        cash=min(account.cash, account.buying_power),
        equity=account.equity,
        fee_rate=ONE_WAY_FEE,
    )
    if qty < 1:
        return None
    return OrderRequest(symbol=decision.symbol, side="buy", type="limit", qty=float(qty), limit_price=price)


def pick_small_tier_etf(prices: dict[str, float], cash: float, fee_rate: float = ONE_WAY_FEE) -> str | None:
    """Prefer the primary broad ETF, then the cheapest name that still fits one share."""

    ordered = (SMALL_TIER_PRIMARY, *[symbol for symbol in SMALL_TIER_ETF_UNIVERSE if symbol != SMALL_TIER_PRIMARY])
    for symbol in ordered:
        price = prices.get(symbol)
        if price is None:
            continue
        if affordable_whole_shares(price, cash, fee_rate) >= 1:
            return symbol
    return None
