from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from .ai_agent_lens.entry_gate import (
    EntryLensFacts,
    EntryLensHooks,
    evaluate_entry,
)
from .brokers.common import BrokerOrderError, BrokerRequestError
from .config import AiAgentLensSettings
from .brokers.kis_reconciliation import KISOpenOrder
from .live_canary_audit import BoundedCanaryAuditLog
from .live_canary_operations import (
    CanaryRuntimeBlocked,
    post_order,
    require_audit,
    reserve_get_calls,
)
from .live_canary_policy import CANARY_POLICY, OrderSide
from .live_canary_pricing import CanaryExitPriceError, marketable_exit_price
from .live_canary_rules import (
    CanaryEntryContext,
    CanaryExitSnapshot,
    entry_block_reason,
    exit_reason,
)
from .live_canary_selection import DailyGetBudget, CanaryScanRequest, scan_canary_candidates
from .live_canary_state import (
    CanaryState,
    CanaryStateStore,
    JsonValue,
    OrderIntent,
)
from .market_hours import MarketSession
from .models import AccountSnapshot, Bar, OrderRequest, Position


class CanaryExecutionBroker(Protocol):
    def get_account(self, refresh: bool = False) -> AccountSnapshot: ...

    def get_overseas_buying_power(self, symbol: str, order_price: float | None = None) -> float: ...

    def get_latest_price(self, symbol: str) -> float: ...

    def get_trade_volume_universe(self, universe: set[str]) -> tuple[str, ...]: ...

    def get_price_detail(self, symbol: str) -> Mapping[str, str | int | float | None]: ...

    def get_best_quote(self, symbol: str) -> Mapping[str, str | int | float | None]: ...

    def submit_order(self, order: OrderRequest) -> Mapping[str, JsonValue]: ...

    def list_positions(self, refresh: bool = False) -> dict[str, Position]: ...

    def list_open_orders(self) -> tuple[KISOpenOrder, ...]: ...


def maybe_buy(
    state: CanaryState,
    broker: CanaryExecutionBroker,
    store: CanaryStateStore,
    symbols: frozenset[str],
    session: MarketSession,
    now: datetime,
    audit: BoundedCanaryAuditLog,
    market_date: str,
    *,
    lens_settings: AiAgentLensSettings | None = None,
    entry_lens: EntryLensHooks | None = None,
) -> tuple[CanaryState, int]:
    blocked = entry_block_reason(
        CanaryEntryContext(
            session,
            now,
            state.owned_symbol is not None,
            state.entry_attempts,
            state.round_trips,
        )
    )
    shadow_only = blocked in {
        "entry_attempt_limit_reached",
        "round_trip_limit_reached",
    }
    if blocked:
        require_audit(audit, market_date, "entry_scan_blocked", {"reason": blocked})
        if not shadow_only or not session.is_open:
            return state, 0
    if state.cooldown_until is not None and now < datetime.fromisoformat(state.cooldown_until):
        require_audit(audit, market_date, "entry_scan_blocked", {"reason": "cooldown_active"})
        return state, 0
    reserved_calls = (
        CANARY_POLICY.max_detail_get_calls
        + CANARY_POLICY.maximum_entry_auxiliary_get_calls
    )
    state = reserve_get_calls(state, store, reserved_calls)
    account = broker.get_account(refresh=True)
    budget = DailyGetBudget()
    selected = scan_canary_candidates(
        CanaryScanRequest(symbols, Decimal(str(account.cash)), budget),
        broker,
    )
    fields: dict[str, JsonValue] = {
        "reason": selected.reason,
        "ranked_symbols": list(selected.ranked_symbols),
        "inspected_symbols": list(selected.inspected_symbols),
        "get_calls": selected.get_calls,
        "reserved_get_calls": reserved_calls,
        "selected_symbol": selected.candidate.symbol if selected.candidate else None,
    }
    require_audit(audit, market_date, "entry_scan", fields)
    if shadow_only or selected.candidate is None:
        return state, 0
    candidate = selected.candidate
    fresh = broker.get_account(refresh=True)
    buying_power = broker.get_overseas_buying_power(
        candidate.symbol,
        float(candidate.entry_price),
    )
    required = candidate.entry_price + CANARY_POLICY.reserved_fee_buffer_usd
    if (
        fresh.cash < float(CANARY_POLICY.total_cash_gate_usd)
        or buying_power < float(CANARY_POLICY.total_cash_gate_usd)
        or candidate.entry_price > CANARY_POLICY.entry_limit_price_usd
        or required > CANARY_POLICY.total_cash_gate_usd
    ):
        return state, 0
    state = reserve_get_calls(
        state,
        store,
        CANARY_POLICY.maximum_reconciliation_pages * 2,
    )
    try:
        positions = broker.list_positions(refresh=True)
        open_orders = broker.list_open_orders()
    except (
        BrokerOrderError,
        BrokerRequestError,
        ConnectionError,
        OSError,
        TimeoutError,
        ValueError,
    ):
        require_audit(
            audit,
            market_date,
            "entry_scan_blocked",
            {"reason": "entry_reconciliation_get_failed"},
        )
        return state, 0
    if positions or open_orders:
        manual = state.require_manual_reconciliation()
        store.save(manual)
        require_audit(
            audit,
            market_date,
            "entry_scan_blocked",
            {"reason": "foreign_position_or_order_before_entry"},
        )
        return manual, 0
    state, lens_allows_entry = _apply_canary_entry_lens(
        state,
        broker,
        store,
        audit,
        market_date,
        candidate.symbol,
        fresh.equity,
        now,
        lens_settings,
        entry_lens,
    )
    if not lens_allows_entry:
        return state, 0
    intent = OrderIntent(
        candidate.symbol,
        OrderSide.BUY,
        CANARY_POLICY.quantity,
        candidate.entry_price,
    )
    return post_order(state, intent, broker, store, now)


def _apply_canary_entry_lens(
    state: CanaryState,
    broker: CanaryExecutionBroker,
    store: CanaryStateStore,
    audit: BoundedCanaryAuditLog,
    market_date: str,
    symbol: str,
    equity: float,
    now: datetime,
    lens_settings: AiAgentLensSettings | None,
    entry_lens: EntryLensHooks | None,
) -> tuple[CanaryState, bool]:
    """Return whether the fixed one-share canary buy may still be posted."""

    if lens_settings is None or not lens_settings.enabled:
        return state, True
    hooks = entry_lens or EntryLensHooks()
    if hooks.config_error:
        require_audit(
            audit,
            market_date,
            "entry_scan_blocked",
            {"reason": hooks.config_error},
        )
        return state, False
    if hooks.bars_for is None and callable(getattr(broker, "get_stock_bars", None)):
        state = reserve_get_calls(state, store, 1)
    try:
        bars, htf_bars = _canary_lens_bars(symbol, broker, hooks)
    except (
        BrokerOrderError,
        BrokerRequestError,
        ConnectionError,
        KeyError,
        LookupError,
        OSError,
        RuntimeError,
        TimeoutError,
        TypeError,
        ValueError,
    ):
        require_audit(
            audit,
            market_date,
            "entry_scan_blocked",
            {"reason": "lens_bars_unavailable"},
        )
        return state, False
    supplied = hooks.facts or EntryLensFacts()
    facts = EntryLensFacts(
        equity_day=supplied.equity_day or market_date,
        equity=equity if supplied.equity is None else supplied.equity,
        closed_trade_pnl=supplied.closed_trade_pnl,
        slippage_pct=supplied.slippage_pct,
        as_of=supplied.as_of or now,
    )
    journal_path = hooks.journal_path
    if journal_path is None and lens_settings.journal_path:
        journal_path = Path(lens_settings.journal_path)
    decision = evaluate_entry(
        lens_settings,
        side="buy",
        quantity=float(CANARY_POLICY.quantity),
        notional=None,
        bars=bars,
        htf_bars=htf_bars,
        symbol=symbol,
        timeframe="1Day",
        facts=facts,
        monitor=hooks.monitor,
        journal_path=journal_path,
    )
    require_audit(
        audit,
        market_date,
        "entry_lens",
        {
            "reason": decision.reason,
            "verdict": decision.verdict,
            "allowed": decision.allowed,
            "kill_switch": decision.kill_switch,
        },
    )
    if not decision.allowed:
        return state, False
    if decision.quantity is not None and int(decision.quantity) != CANARY_POLICY.quantity:
        require_audit(
            audit,
            market_date,
            "entry_scan_blocked",
            {"reason": "lens_reduce_size_blocked_fixed_canary_quantity"},
        )
        return state, False
    return state, True


def _canary_lens_bars(
    symbol: str,
    broker: CanaryExecutionBroker,
    hooks: EntryLensHooks,
) -> tuple[Sequence[Bar], Sequence[Bar] | None]:
    if hooks.bars_for is not None:
        return hooks.bars_for(symbol)
    getter = getattr(broker, "get_stock_bars", None)
    if not callable(getter):
        return (), None
    payload = getter([symbol], "1Day", "19700101", None, 300)
    if not isinstance(payload, Mapping):
        return (), None
    rows = payload.get(symbol, ())
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return (), None
    return tuple(rows), None


def maybe_sell(
    state: CanaryState,
    broker: CanaryExecutionBroker,
    store: CanaryStateStore,
    session: MarketSession,
    now: datetime,
    audit: BoundedCanaryAuditLog,
    market_date: str,
) -> tuple[CanaryState, int]:
    if not session.is_open:
        require_audit(audit, market_date, "exit_blocked", {"reason": "market_not_open"})
        return state, 0
    if state.exit_attempts >= CANARY_POLICY.maximum_exit_attempts:
        require_audit(
            audit,
            market_date,
            "exit_blocked",
            {"reason": "exit_attempt_limit_reached"},
        )
        return state, 0
    if state.confirmed_entry_price_usd is None or state.owned_symbol is None:
        return state, 0
    state = reserve_get_calls(state, store, 1)
    current_price = Decimal(str(broker.get_latest_price(state.owned_symbol)))
    reason = exit_reason(
        CanaryExitSnapshot(
            float(state.confirmed_entry_price_usd),
            float(current_price),
            now,
            datetime.fromisoformat(session.closes_at),
        )
    )
    require_audit(
        audit,
        market_date,
        "position_tick",
        {"symbol": state.owned_symbol, "price": float(current_price), "reason": reason},
    )
    if reason == "hold":
        return state, 0
    state = reserve_get_calls(state, store, 1)
    try:
        limit_price = marketable_exit_price(
            broker.get_best_quote(state.owned_symbol),
            state.last_exit_limit_price_usd,
        )
    except CanaryExitPriceError as error:
        raise CanaryRuntimeBlocked(str(error)) from error
    intent = OrderIntent(
        state.owned_symbol,
        OrderSide.SELL,
        CANARY_POLICY.quantity,
        limit_price,
    )
    state = reserve_get_calls(
        state,
        store,
        CANARY_POLICY.maximum_reconciliation_pages,
    )
    return post_order(state, intent, broker, store, now)
