"""Low-turnover ETF core mode (opt-in, default off).

Backtests at a $135 account, 0.45% fee per side and whole shares showed that
only holding a broad ETF (SPYM) beat costs. When enabled:
- new automatic buys are limited to the ``etf_core_symbols`` whitelist; any
  other symbol is held back with ``etf_core_symbol_blocked``;
- a whitelisted ETF is bought once (whole shares only) when available cash
  covers ``price * (1 + etf_core_fee_rate)``, and is not added to while held;
- buys stop after ``etf_core_max_orders_per_month`` ETF core orders in the
  current US/Eastern month (sells are counted but never blocked), and no
  re-entry is made within ``etf_core_reentry_cooldown_days`` of a core ETF
  sell (no sell->rebuy churn);
- with ``etf_core_hold_without_tight_stops`` the narrow fixed stop / take
  profit / trailing / ATR / time exits that churn fees are skipped for core
  ETFs only; a wide catastrophe stop stays, and every account-level guard
  (settings, daily loss, risk manager, exit policy) is untouched.
Small-cap positions held before the switch keep the legacy exit rules; they
are never force-sold by this mode.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from math import floor, isfinite
from pathlib import Path

from .market_hours import EASTERN
from .models import AccountSnapshot, OrderRequest, Position, TradeDecision
from .strategy_config import StrategyConfig

SYMBOL_BLOCKED = "etf_core_symbol_blocked"
ALREADY_HELD = "etf_core_already_held"
INSUFFICIENT_CASH = "etf_core_insufficient_cash"
MONTHLY_CAP = "etf_core_monthly_order_cap"
REENTRY_COOLDOWN = "etf_core_reentry_cooldown"
INVALID_PRICE = "etf_core_invalid_price"
ENTRY = "etf_core_entry"
HOLD = "etf_core_hold"
CATASTROPHE_STOP = "etf_core_catastrophe_stop"


def etf_core_enabled(config: StrategyConfig) -> bool:
    return bool(getattr(config, "etf_core_mode_enabled", False))


def core_symbols(config: StrategyConfig) -> frozenset[str]:
    raw = config.etf_core_symbols
    if isinstance(raw, str):
        raw = raw.split(",")
    return frozenset(str(item).strip().upper() for item in raw if str(item).strip())


def is_core_symbol(config: StrategyConfig, symbol: str) -> bool:
    return etf_core_enabled(config) and symbol.strip().upper() in core_symbols(config)


def holds_without_tight_stops(config: StrategyConfig, symbol: str) -> bool:
    return is_core_symbol(config, symbol) and bool(config.etf_core_hold_without_tight_stops)


def _held(position: Position | None) -> bool:
    return position is not None and isfinite(position.qty) and position.qty > 0


def core_decision(config: StrategyConfig, symbol: str, latest_price: float,
                  position: Position | None) -> TradeDecision | None:
    """Replace the technical signal while the mode is on; None keeps legacy logic."""
    if not etf_core_enabled(config):
        return None
    if _held(position):
        if holds_without_tight_stops(config, symbol):
            return TradeDecision(symbol, "hold", 0, latest_price, [HOLD])
        return None  # pre-existing small caps / core without hold flag: legacy exits
    if not is_core_symbol(config, symbol):
        return TradeDecision(symbol, "hold", 0, latest_price, [SYMBOL_BLOCKED])
    return TradeDecision(symbol, "buy", config.buy_score, latest_price, [ENTRY],
                         latest_price * config.etf_core_catastrophe_stop_pct)


def core_protective_exit(config: StrategyConfig, symbol: str, position: Position,
                         latest_price: float) -> TradeDecision | None:
    """Only the wide catastrophe stop applies to a held core ETF."""
    stop = config.etf_core_catastrophe_stop_pct
    if isfinite(stop) and 0 < stop < 1 and latest_price <= position.avg_entry_price * (1 - stop):
        return TradeDecision(symbol, "sell", 99, latest_price, [CATASTROPHE_STOP])
    return None


def affordable_whole_shares(config: StrategyConfig, price: float, available_cash: float) -> int:
    fee = config.etf_core_fee_rate
    if not all(isfinite(v) for v in (price, available_cash, fee)) or price <= 0 or fee < 0:
        return 0
    return max(floor(available_cash / (price * (1 + fee))), 0)


def buy_gate(config: StrategyConfig, symbol: str, order: OrderRequest | None, price: float,
             available_cash: float, position: Position | None,
             orders_this_month: int | None,
             days_since_sell: float | None = None) -> tuple[OrderRequest | None, str | None]:
    """Whole-share, cash+fee and turnover gate for one buy order (sells pass)."""
    if order is None or order.side != "buy" or not etf_core_enabled(config):
        return order, None
    if not is_core_symbol(config, symbol):
        return None, SYMBOL_BLOCKED
    if _held(position):
        return None, ALREADY_HELD
    if orders_this_month is not None and orders_this_month >= config.etf_core_max_orders_per_month:
        return None, MONTHLY_CAP
    if days_since_sell is not None and days_since_sell < config.etf_core_reentry_cooldown_days:
        return None, REENTRY_COOLDOWN
    price = order.limit_price if order.limit_price else price
    if not isfinite(price) or price <= 0:
        return None, INVALID_PRICE
    affordable = affordable_whole_shares(config, price, available_cash)
    if affordable < 1:
        return None, INSUFFICIENT_CASH
    requested = floor(order.qty) if order.qty is not None else floor((order.notional or 0.0) / price)
    qty = min(requested, affordable)
    if qty < 1:
        return None, INSUFFICIENT_CASH
    return replace(order, type="limit", qty=float(qty), notional=None, limit_price=price), None


def is_core_entry(config: StrategyConfig, symbol: str, decision: TradeDecision) -> bool:
    """True for a whitelisted ETF buy while the mode is on (uses the core sizing path)."""
    return decision.action == "buy" and is_core_symbol(config, symbol)


def core_buy_order(config: StrategyConfig, decision: TradeDecision, account: AccountSnapshot,
                   position: Position | None) -> OrderRequest | None:
    """Small-account whole-share sizing for a core ETF.

    Replaces the per-trade percentage sizing (position pct, ATR risk, minimum
    notional) only for whitelisted ETFs: keeps a cash buffer, requires cash to
    cover price * (1 + fee) per share and buys at least one whole share.
    """
    if not is_core_entry(config, decision.symbol, decision) or _held(position):
        return None
    price = decision.latest_price
    values = (account.cash, account.equity, account.buying_power, price)
    if not all(isfinite(v) and v >= 0 for v in values) or price <= 0:
        return None
    buffer = config.etf_core_cash_buffer_pct
    if not isfinite(buffer) or not 0 <= buffer < 1:
        return None
    spendable = min(account.cash, account.buying_power)
    available = spendable - account.equity * buffer
    qty = affordable_whole_shares(config, price, available)
    if qty < 1 and affordable_whole_shares(config, price, spendable) >= 1:
        qty = 1
    if qty < 1 or qty * price * (1 + config.etf_core_fee_rate) > spendable:
        return None
    return OrderRequest(symbol=decision.symbol, side="buy", type="limit",
                        qty=float(qty), limit_price=price)


def core_risk_limits(limits):
    """Learned limits for a core ETF buy: keep daily order count and daily loss
    limit, replace the small-cap per-name/notional/risk sizing caps."""
    if limits is None:
        return None
    return replace(limits, max_single_position_pct=1.0, max_order_notional=float("inf"),
                   risk_per_trade_pct=1.0,
                   max_total_exposure_pct=None if limits.cash_only_portfolio is True else 1.0)


class EtfCoreOrderLedger:
    """Per-month count of ETF core orders; persisted when a path is given."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.months: dict[str, int] = {}
        self.last_sell_at: datetime | None = None
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.months = {str(k): int(v) for k, v in raw.get("months", {}).items()}
                last = raw.get("last_sell_at")
                self.last_sell_at = datetime.fromisoformat(last) if last else None
            except (OSError, ValueError, AttributeError, TypeError):
                self.months, self.last_sell_at = {}, None

    @staticmethod
    def month_key(now: datetime) -> str:
        return now.astimezone(EASTERN).strftime("%Y-%m")

    def count(self, now: datetime) -> int:
        return self.months.get(self.month_key(now), 0)

    def days_since_sell(self, now: datetime) -> float | None:
        if self.last_sell_at is None:
            return None
        return (now - self.last_sell_at).total_seconds() / 86400

    def record(self, now: datetime, side: str = "buy") -> None:
        key = self.month_key(now)
        self.months[key] = self.months.get(key, 0) + 1
        if side == "sell":
            self.last_sell_at = now
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"months": self.months,
                       "last_sell_at": self.last_sell_at.isoformat() if self.last_sell_at else None}
            self.path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
