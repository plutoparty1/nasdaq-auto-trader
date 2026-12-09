"""List cash-affordable shares before technical analysis; never submits orders."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from math import isfinite

from .automatic_selection_data import EntryMarketData, _load_bars, _load_quotes
from .account_budget import AccountBudget
from .brokers.common import BrokerRequestError
from .cash_first_capacity import check_buy_capacity, screen_denies_buy
from .models import TradeDecision
from .market_hours import EASTERN
from .operational_signal_gate import prepare_completed_bars
from .pocket_policy import BudgetRiskManager, POCKET_MAX_OPEN_POSITIONS, cents


def buy_fee(price, risk, settings):
    commission = max(0, risk.estimated_roundtrip_cost_pct - 2 * settings.slippage_pct / 100) / 2
    return cents(max(price * commission, risk.estimated_roundtrip_minimum_cost_usd / 2), up=True)


def screen_dollar_volume(price, volume):
    try:
        value = price * float(volume)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if isfinite(value) and value > 0 else 0.0


def prepare_cash_first_data(request, snapshot, risk_limits):
    market, context = request.market_data, request.entry_context
    account = context.account
    if not all(isfinite(value) and value >= 0 for value in (account.cash, account.equity, account.buying_power)):
        raise BrokerRequestError("cash_screen_account_invalid")
    available = min(account.cash, account.buying_power)
    settings = market.settings
    actual_manager = context.risk_factory(request.config.risk) if context.risk_factory else None
    if actual_manager is None:
        raise BrokerRequestError("cash_screen_risk_manager_required")
    base = actual_manager.config
    try:
        budget = AccountBudget.from_account(account)
    except ValueError as exc:
        raise BrokerRequestError("cash_screen_account_invalid") from exc
    capital = budget.capital_usd
    exposure = sum(max(position.market_value, 0) for position in context.positions.values())
    cash_only = base.cash_only_portfolio is True
    if (cash_only != (risk_limits.cash_only_portfolio is True)
            or cash_only != (risk_limits.max_total_exposure_pct is None)):
        raise BrokerRequestError("cash_screen_portfolio_policy_mismatch")
    if cash_only:
        remaining_exposure = float("inf")
    else:
        total_pct = min(base.max_total_exposure_pct or 1, risk_limits.max_total_exposure_pct)
        remaining_exposure = max(0, capital * total_pct - exposure)
    constrained = replace(base,
        max_position_pct=min(base.max_position_pct, risk_limits.max_single_position_pct),
        max_order_notional=min(base.max_order_notional if base.max_order_notional is not None else float('inf'),
                               risk_limits.max_order_notional, remaining_exposure),
        risk_per_trade_pct=min(base.risk_per_trade_pct, risk_limits.risk_per_trade_pct))
    # The production factory deliberately returns its existing manager, so
    # instantiate the bounded web planner instead of assuming the factory
    # applies a replacement config passed to it.
    risk = BudgetRiskManager(constrained, settings)
    if request.config.mode == "live" and isinstance(actual_manager, BudgetRiskManager):
        # These are upper bounds before fees, not an estimate of purchase power.
        # If even this amount cannot cover the configured price floor, the
        # complete broker search cannot yield a permissible one-share entry.
        capacity = max(0.0, min(available, account.cash-capital*risk.config.min_cash_buffer_pct,
            remaining_exposure, capital*risk.config.max_position_pct, constrained.max_order_notional))
        reasons = []
        if not cash_only and len(context.positions) >= POCKET_MAX_OPEN_POSITIONS:
            reasons.append("entry_position_slots_full")
        if capacity + 1e-9 < settings.min_price_usd:
            reasons.append("entry_capacity_below_minimum_price")
        if reasons:
            market.cash_universe_report = {"method": "cash_first", "screen_complete": False,
                "screen_status": "skipped_no_entry_capacity", "screened_at": None,
                "evaluated_at": request.now.isoformat(), "cash_available_usd": available,
                "entry_capacity_usd": capacity, "minimum_share_price_usd": settings.min_price_usd,
                "held_positions": len(context.positions), "position_slot_limit": None if cash_only else POCKET_MAX_OPEN_POSITIONS,
                "cash_only_portfolio": cash_only,
                "entry_capacity_reasons": reasons, "directory_count": len(snapshot.symbols),
                "cash_affordable_count": None, "plan_candidate_count": 0, "batch_symbols": [],
                "evaluated_in_pass": 0, "rows": [], "error": None}
            return EntryMarketData({}, {}, tuple(reasons))
    # An actual search still requires full provider coverage. Do not present an
    # omitted or incomplete scan as a completed universe.
    raw = market.cash_price_screen({item.symbol for item in snapshot.symbols}, available)
    rows = []
    by_symbol = {}
    for item in raw:
        symbol, price = item["symbol"], item["price"]
        fee = buy_fee(price, risk.config, settings)
        if price + fee > available + 1e-9:
            continue
        decision = TradeDecision(symbol, "buy", 0, price, [], price * request.config.strategy.stop_loss_pct)
        order = risk.build_order(decision, account, context.positions.get(symbol), price)
        reason = ("already_held" if symbol in context.positions else
                  "broker_not_tradeable" if screen_denies_buy(item.get("broker_tradeable")) else
                  "price_range" if not settings.min_price_usd <= price <= settings.max_price_usd else
                  "risk_or_budget" if order is None else "awaiting_evaluation")
        row = {"symbol": symbol, "reference_price": price, "one_share_cash": round(price + fee, 8),
               "plan_quantity": int(order.qty or 0) if order is not None else 0,
               "reason": reason, "evaluated_at": None, "ask": None,
               "broker_screen_flag": item.get("broker_tradeable"), "broker_check": None,
               "dollar_volume": screen_dollar_volume(price, item.get("volume"))}
        rows.append(row)
        by_symbol[symbol] = row
    candidates = sorted((row for row in rows if row["reason"] == "awaiting_evaluation"),
                        key=lambda row: (-row["dollar_volume"], row["symbol"]))
    names = [row["symbol"] for row in candidates]
    market_day = request.now.astimezone(EASTERN).date().isoformat()
    identity = hashlib.sha256(json.dumps([market_day, settings.trading_terms()],
                                         sort_keys=True).encode()).hexdigest()
    batch = market.cash_batch(identity, names, request.shortlist_limit)
    report = {"method": "cash_first", "screen_complete": True,
              "screened_at": market.cash_screened_at, "evaluated_at": request.now.isoformat(),
              "cash_only_portfolio": cash_only,
              "position_slot_limit": None if cash_only else POCKET_MAX_OPEN_POSITIONS,
              "cash_available_usd": available, "directory_count": len(snapshot.symbols),
              "cash_affordable_count": len(rows), "plan_candidate_count": len(names),
              "batch_limit": request.shortlist_limit, "batch_symbols": batch,
              "evaluated_in_pass": 0, "rows": rows, "error": None,
              "price_scope": "broker screening last price; fresh ask required before technical evaluation"}
    market.cash_universe_report = report
    bars_by_symbol, quotes, warnings = {}, {}, []
    for symbol in batch:
        row = by_symbol[symbol]
        try:
            # Quote/cash/risk checks precede history collection and signal evaluation.
            bid, ask = _load_quotes(request, [symbol])[symbol]
            row["ask"], row["one_share_cash"] = ask, round(ask + buy_fee(ask, risk.config, settings), 8)
            plan = TradeDecision(symbol, "buy", 0, ask, [], ask * request.config.strategy.stop_loss_pct)
            if row["one_share_cash"] > available + 1e-9:
                row["reason"] = "quote_exceeds_cash"
                continue
            if risk.build_order(plan, account, context.positions.get(symbol), ask) is None:
                row["reason"] = "risk_or_budget_at_ask"
                continue
            # A screening flag is not an account/quantity authorization. Require
            # a fresh GET at this symbol and ask even for familiar flag values.
            try:
                checked_account, check = check_buy_capacity(market, account, symbol, ask, row["one_share_cash"])
            except (BrokerRequestError, OSError):
                row["reason"], row["plan_quantity"] = "broker_buy_capacity_unavailable", 0
                continue
            row["broker_check"] = check
            checked_plan = risk.build_order(plan, checked_account, context.positions.get(symbol), ask)
            if (not check["one_share_affordable"] or checked_plan is None
                    or checked_plan.qty > check["available_quantity"] + 1e-9):
                row["reason"], row["plan_quantity"] = "broker_buy_capacity_insufficient", 0
                continue
            row["plan_quantity"] = int(checked_plan.qty)
            bars = _load_bars(request, [symbol]).get(symbol, [])
            if request.completed_bars_only:
                bars = prepare_completed_bars(bars, request.config.timeframe, request.now)
            if not bars:
                row["reason"] = "history_missing"
                continue
            bars_by_symbol[symbol], quotes[symbol] = bars, (bid, ask)
            row["reason"] = "awaiting_signal"
        except (BrokerRequestError, OSError, KeyError):
            row["reason"] = "quote_or_history_unavailable"
        finally:
            row["evaluated_at"] = request.now.isoformat()
            market.cash_evaluated.add(symbol)
    report["evaluated_in_pass"] = len(market.cash_evaluated.intersection(names))
    market.save_cash_report()
    return EntryMarketData(bars_by_symbol, quotes, tuple(warnings))


def finish_cash_first_report(request, quality, eligibility, selection):
    market = request.market_data
    report = market.cash_universe_report
    rows = {row["symbol"]: row for row in report["rows"]}
    for symbol, reasons in quality.rejected.items():
        rows[symbol]["reason"] = "market_quality:" + ",".join(reasons)
    for warning in eligibility.warnings:
        parts = warning.split(":", 2)
        if len(parts) >= 2 and parts[1] in rows:
            rows[parts[1]]["reason"] = parts[0] + (":" + parts[2] if len(parts) == 3 else "")
    for symbol in eligibility.eligible_symbols:
        rows[symbol]["reason"] = "selected" if symbol in selection.selected_symbols else "strategy_rank_or_threshold"
    report["selected_symbols"] = list(selection.selected_symbols)
    market.save_cash_report()
