"""Read-only operating evidence for the research and daily reports.

The three populations are deliberately separate: selection events, symbol
decisions, and broker-reported orders with a fill. No data here grants authority.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

from .pocket_policy import POCKET_MAX_OPEN_POSITIONS

EASTERN = ZoneInfo("America/New_York")
MAX_AUDIT_BYTES = 16 * 1024 * 1024
MAX_AUDIT_ROW_BYTES = 128 * 1024
MAX_SCREEN_BYTES = 4 * 1024 * 1024
ACCOUNT_MAX_AGE_SECONDS = 180
LOOKBACK_DAYS = 14
_REASON = re.compile(r"[a-z][a-z0-9_]{0,79}\Z")
_EVENTS = {"selection_completed", "selection_blocked", "operational_decision"}
_CAPACITY_REASONS = {"entry_position_slots_full", "entry_capacity_below_minimum_price"}


def _stamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _code(value):
    if not value:
        return "unspecified"
    return value if isinstance(value, str) and _REASON.fullmatch(value) else "other"


def _number(value):
    return value if type(value) in (int, float) and 0 <= value < math.inf else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _tail(path):
    coverage = {"status": "available", "bytes_read": 0, "truncated": False,
                "invalid_rows": 0, "duplicate_events": 0, "first_observed_at": None, "last_observed_at": None}
    try:
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            start = max(0, size - MAX_AUDIT_BYTES)
            cut_line = False
            if start:
                source.seek(start - 1)
                cut_line = source.read(1) != b"\n"
            source.seek(start)
            data = source.read(size - start)
    except FileNotFoundError:
        coverage["status"] = "missing"
        return (), coverage
    except OSError:
        coverage["status"] = "unavailable"
        return (), coverage
    coverage.update(bytes_read=len(data), truncated=bool(start))
    if cut_line:
        data = data.partition(b"\n")[2]
    return data.splitlines(), coverage


def _market_day(stamp):
    return stamp.astimezone(EASTERN).date().isoformat()


def _observed_sessions(root, now, start_day, end_day, trades, account_id):
    sessions = {}

    def session(day):
        return sessions.setdefault(day, {"market_date": day, "selection_completed": 0,
            "selection_blocked": 0, "selection_status_counts": Counter(), "selection_reason_counts": Counter(),
            "symbol_decisions": 0, "decision_action_counts": Counter(), "decision_reason_counts": Counter(),
            "exit_quote_reason_counts": Counter(), "new_buy_attempts": None,
            "broker_reported_filled_orders": {"buy": 0, "sell": 0}})

    lines, coverage = _tail(root / "ai_quant_lab" / "audit.jsonl")
    seen = set()
    first = last = None
    for line in lines:
        try:
            if len(line) > MAX_AUDIT_ROW_BYTES:
                raise ValueError("oversized_event")
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("invalid_event")
            when = _stamp(event.get("timestamp"))
            if when is None or when > now:
                raise ValueError("invalid_timestamp")
        except (ValueError, UnicodeError, RecursionError):
            coverage["invalid_rows"] += 1
            continue
        first = min(first, when) if first else when
        last = max(last, when) if last else when
        kind = event.get("event_type")
        day = _market_day(when)
        if not isinstance(kind, str) or kind not in _EVENTS or not start_day <= day <= end_day:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            coverage["invalid_rows"] += 1
            continue
        key = event.get("event_id")
        if not isinstance(key, str) or not 0 < len(key) <= 128:
            key = hashlib.sha256(line).hexdigest()
        if key in seen:
            coverage["duplicate_events"] += 1
            continue
        seen.add(key)
        row = session(day)
        if kind != "operational_decision":
            row[kind] += 1
            row["selection_status_counts"][_code(payload.get("status") or ("blocked" if kind == "selection_blocked" else None))] += 1
            row["selection_reason_counts"][_code(payload.get("reason"))] += 1
            continue
        row["symbol_decisions"] += 1
        row["decision_action_counts"][_code(payload.get("action"))] += 1
        raw_reasons = payload.get("reasons")
        reasons = {_code(r) for r in raw_reasons} if isinstance(raw_reasons, list) else {"unspecified"}
        row["decision_reason_counts"].update(reasons)
        row["exit_quote_reason_counts"].update(r for r in reasons if r.startswith("exit_quote_"))
    if coverage["status"] == "available" and (coverage["truncated"] or coverage["invalid_rows"]):
        coverage["status"] = "partial"
    coverage["first_observed_at"] = first.isoformat() if first else None
    coverage["last_observed_at"] = last.isoformat() if last else None
    unknown_trades = 0
    for trade in trades:
        when = _stamp(trade.get("at")) if isinstance(trade, dict) else None
        side = trade.get("side") if isinstance(trade, dict) else None
        if when is None or when > now or side not in ("buy", "sell"):
            unknown_trades += 1
            continue
        day = _market_day(when)
        if start_day <= day <= end_day:
            session(day)["broker_reported_filled_orders"][side] += 1

    ledger_status = "account_scope_unavailable"
    if account_id:
        path = root / "pocket_web" / "live-account.sqlite3"
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                counts = db.execute("""
                    SELECT day, count(*) FROM (
                        SELECT day FROM buy_attempts WHERE account=? AND day BETWEEN ? AND ?
                        UNION ALL
                        SELECT day FROM buy_attempts_v2 WHERE account=? AND day BETWEEN ? AND ?
                    ) GROUP BY day
                """, (account_id, start_day, end_day, account_id, start_day, end_day)).fetchall()
            for day, count in counts:
                session(day)["new_buy_attempts"] = count
            for row in sessions.values():
                if row["new_buy_attempts"] is None:
                    row["new_buy_attempts"] = 0
            ledger_status = "available"
        except (OSError, sqlite3.Error):
            ledger_status = "unavailable"
    return [sessions[key] for key in sorted(sessions, reverse=True)], coverage, ledger_status, unknown_trades


def _cash_screen(root, market_date, now):
    try:
        with (root / "research" / "cash-universe.json").open("rb") as source:
            data = source.read(MAX_SCREEN_BYTES + 1)
        if len(data) > MAX_SCREEN_BYTES:
            return {"status": "oversized"}
        screen = json.loads(data)
    except FileNotFoundError:
        return {"status": "missing"}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {"status": "unavailable"}
    if not isinstance(screen, dict) or screen.get("method") != "cash_first":
        return {"status": "invalid"}
    when = _stamp(screen.get("evaluated_at"))
    if when is None or when > now:
        return {"status": "invalid_timestamp"}
    day = _market_day(when)
    observed = {"evaluated_at": when.isoformat(), "market_date": day,
                "matches_report_market_date": day == market_date,
                "cash_only_portfolio": screen.get("cash_only_portfolio") is True,
                "directory_count": _count(screen.get("directory_count"))}
    if screen.get("screen_status") == "skipped_no_entry_capacity" and screen.get("screen_complete") is False:
        reasons = screen.get("entry_capacity_reasons")
        if isinstance(reasons, list) and reasons and all(isinstance(r, str) and r in _CAPACITY_REASONS for r in reasons):
            return {"status": "skipped_no_entry_capacity", **observed, "screen_complete": False,
                "screened_at": None, "cash_affordable_count": None, "plan_candidate_count": 0,
                "cumulative_evaluations_in_pass": 0, "row_reason_counts": None,
                "entry_capacity_reasons": list(dict.fromkeys(reasons)),
                "entry_capacity_usd": _number(screen.get("entry_capacity_usd")),
                "minimum_share_price_usd": _number(screen.get("minimum_share_price_usd")),
                "held_positions": _count(screen.get("held_positions")),
                "position_slot_limit": _count(screen.get("position_slot_limit")), "error": None,
                "scope": "broker screen not requested because an existing entry limit ruled out a new position"}
    rows = screen.get("rows")
    affordable = _count(screen.get("cash_affordable_count"))
    reasons = Counter(_code(str(row.get("reason") or "").split(":", 1)[0]) for row in rows
                      if isinstance(row, dict)) if isinstance(rows, list) else Counter()
    complete = screen.get("screen_complete") is True
    rows_match = isinstance(rows, list) and affordable is not None and affordable == sum(reasons.values()) == len(rows)
    screened = _stamp(screen.get("screened_at"))
    return {"status": "observed" if complete and rows_match else "incomplete", **observed, "screen_complete": complete,
        "screened_at": screened.isoformat() if screened and screened <= now else None,
        "cash_affordable_count": affordable, "plan_candidate_count": _count(screen.get("plan_candidate_count")),
        "cumulative_evaluations_in_pass": _count(screen.get("evaluated_in_pass")),
        "row_reason_counts": dict(reasons) if complete and rows_match else None,
        "error": _code(screen.get("error")) if screen.get("error") else None,
        "scope": "latest saved screen only; cumulative evaluations are not orders or fills"}


def collect_operations_feedback(root: Path, state: dict, *, now: datetime, market_date: str,
                                account_id: str = "", position_limit: int | None = POCKET_MAX_OPEN_POSITIONS):
    """Summarize an already-read account snapshot and bounded local evidence."""
    start_day = (date.fromisoformat(market_date) - timedelta(days=LOOKBACK_DAYS - 1)).isoformat()
    trades = state.get("trades") or ()
    sessions, audit_coverage, ledger_status, unknown_trades = _observed_sessions(
        root, now, start_day, market_date, trades, account_id)
    screen = _cash_screen(root, market_date, now)
    budget = state.get("account_budget") or {}
    cash_only = position_limit is None or budget.get("cash_only_portfolio") is True
    if cash_only:
        position_limit = None
    screen["matches_active_portfolio_policy"] = screen.get("cash_only_portfolio") is cash_only
    observed = _stamp(state.get("last_scan"))
    age = (now - observed).total_seconds() if observed else None
    entry = _number(budget.get("max_entry_including_fee_usd"))
    min_price = _number((state.get("settings") or {}).get("min_price_usd"))
    positions = len(state.get("positions") or ())
    pending = len(state.get("open_orders") or ())
    current = (budget.get("status") == "available" and not state.get("error") and not state.get("stale")
               and not state.get("busy") and age is not None and 0 <= age <= ACCOUNT_MAX_AGE_SECONDS)
    capacity_reasons = []
    if current:
        if entry is not None and min_price is not None and entry < min_price:
            capacity_reasons.append("entry_capacity_below_minimum_share_price")
        if position_limit is not None and positions >= position_limit:
            capacity_reasons.append("position_slots_full")
        if pending:
            capacity_reasons.append("open_orders_present")
    total_decisions = sum(row["symbol_decisions"] for row in sessions)
    stale_quotes = sum(row["exit_quote_reason_counts"].get("exit_quote_stale", 0) for row in sessions)
    diagnostics = list(capacity_reasons)
    if stale_quotes:
        diagnostics.append("recorded_exit_quote_staleness")
    if (screen["status"] == "observed" and screen["matches_report_market_date"] and screen["matches_active_portfolio_policy"]
            and screen["plan_candidate_count"] == 0):
        diagnostics.append("latest_cash_screen_has_no_entry_plans")
    if (screen["status"] == "skipped_no_entry_capacity" and screen["matches_report_market_date"]
            and screen["matches_active_portfolio_policy"]):
        diagnostics.append("latest_cash_screen_skipped_by_entry_capacity")
    return {"schema_version": 1, "as_of": now.isoformat(), "market_date": market_date,
        "scope": "descriptive operating evidence only; not parameter fitting, profitability, or promotion authority",
        "broker_reported_fills": len(trades),
        "buys": sum(isinstance(t, dict) and t.get("side") == "buy" for t in trades),
        "sells": sum(isinstance(t, dict) and t.get("side") == "sell" for t in trades),
        "account_capacity": {"status": "current" if current else "stale_or_unavailable", "observed_at": observed.isoformat() if observed else None,
            "age_seconds": age, "cash_usd": _number(budget.get("cash_usd")),
            "cash_only_portfolio": cash_only,
            "spendable_cash_usd": _number(budget.get("spendable_cash_usd")),
            "cash_buffer_usd": _number(budget.get("cash_buffer_usd")),
            "purchase_cash_usd": _number(budget.get("purchase_cash_usd")),
            "remaining_total_exposure_usd": None if cash_only else _number(budget.get("remaining_total_exposure_usd")),
            "max_entry_including_fee_usd": entry, "minimum_share_price_usd": min_price,
            "positions": positions, "position_limit": position_limit, "open_orders": pending,
            "observed_constraints": capacity_reasons},
        "latest_cash_screen": screen, "sessions": sessions,
        "recorded_symbol_decisions": total_decisions, "recorded_stale_exit_quote_decisions": stale_quotes,
        "diagnostics": diagnostics,
        "coverage": {"market_dates": [start_day, market_date], "selection_and_decision_audit": audit_coverage,
            "audit_scope": "production profile; event rows do not carry a broker account identifier",
            "buy_attempt_ledger": ledger_status, "broker_orders_with_unknown_date_or_side": unknown_trades,
            "fill_scope": "broker-reported original orders with positive filled quantity, grouped by submission US date",
            "decision_scope": "one recorded symbol decision per event; reason counts can overlap"}}
