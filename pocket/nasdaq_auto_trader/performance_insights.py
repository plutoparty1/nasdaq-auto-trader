"""Read-only realized and unrealized performance math for the pocket dashboard.

Numbers come from a realized-PnL ledger or from fills already on hand.
This module does not place orders, read broker credentials, or change strategy.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "pocket-realized-pnl/v1"
STOP_REASONS = frozenset({"fixed_stop_loss", "atr_stop_loss"})
TRAILING_REASONS = frozenset({"trailing_profit_protection"})
TAKE_PROFIT_REASONS = frozenset({"fixed_take_profit", "atr_take_profit"})
EXIT_ORDER = ("stop", "trailing", "take_profit", "signal", "unknown")
EXIT_LABELS = {
    "stop": "손절",
    "trailing": "트레일링 이익보호",
    "take_profit": "익절",
    "signal": "일반 매도 신호",
    "unknown": "기록 없음",
}
HOLD_ORDER = ("same_day", "d1_3", "d4_10", "d11_plus", "unknown")
HOLD_LABELS = {
    "same_day": "당일 청산",
    "d1_3": "1~3일",
    "d4_10": "4~10일",
    "d11_plus": "11일 이상",
    "unknown": "보유기간 없음",
}
SAMPLE_FLOOR = 10
LEDGER_STALE_AFTER = timedelta(hours=24)
MAX_LEDGER_BYTES = 1_500_000
LEDGER_NAMES = ("pnl_ledger.json",)
PAPER_NAMES = ("ai_agent_lens_paper_report.json", "paper_report.json")
BACKTEST_NAMES = ("backtest_report.json", "ai_agent_lens_backtest_report.json")
USD = Decimal("0.0001")
KRW = Decimal("1")
PCT = Decimal("0.1")


class InsightError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _decimal(value: Any, code: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InsightError(code)
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise InsightError(code)
        number = Decimal(str(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except Exception as exc:
            raise InsightError(code) from exc
    else:
        raise InsightError(code)
    if not number.is_finite():
        raise InsightError(code)
    return number


def _money(value: Decimal, quantum: Decimal = USD) -> float:
    return float(value.quantize(quantum, rounding=ROUND_HALF_UP))


def _pct(part: Decimal, whole: Decimal) -> float | None:
    if whole == 0:
        return None
    return float((part / abs(whole) * Decimal(100)).quantize(PCT, rounding=ROUND_HALF_UP))


def _text(value: Any, code: str, *, limit: int) -> str:
    if not isinstance(value, str):
        raise InsightError(code)
    text = value.strip()
    if not text or len(text) > limit:
        raise InsightError(code)
    return text


def _symbol(value: Any) -> str:
    text = _text(value, "symbol", limit=12).upper()
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for ch in text):
        raise InsightError("symbol")
    return text


def _reasons(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise InsightError("reasons")
    cleaned = []
    for item in value:
        text = _text(item, "reasons", limit=64)
        if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_" for ch in text):
            raise InsightError("reasons")
        cleaned.append(text)
    return cleaned


def _exit_class(reasons: Sequence[str]) -> str:
    found = set(reasons)
    if found & STOP_REASONS:
        return "stop"
    if found & TRAILING_REASONS:
        return "trailing"
    if found & TAKE_PROFIT_REASONS:
        return "take_profit"
    if reasons:
        return "signal"
    return "unknown"


def _hold_bucket(days: int | None) -> str:
    if days is None:
        return "unknown"
    if days <= 0:
        return "same_day"
    if days <= 3:
        return "d1_3"
    if days <= 10:
        return "d4_10"
    return "d11_plus"


def _optional_day(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = _text(value, "exit_date", limit=10)
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise InsightError("exit_date") from exc
    return text


def _hold_days(value: Any) -> int | None:
    if value is None or value == "":
        return None
    number = _decimal(value, "hold_days")
    if number < 0 or number != number.to_integral_value():
        raise InsightError("hold_days")
    return int(number)


def classify_exit(reasons: Sequence[str]) -> str:
    return _exit_class(_reasons(list(reasons)))


def normalize_round_trip(row: Mapping[str, Any], *, require_fees: bool) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        raise InsightError("trade")
    gross = _decimal(row.get("gross_pnl_usd"), "gross_pnl_usd")
    fee_raw = row.get("fee_usd")
    net_raw = row.get("net_pnl_usd")
    fee = None if fee_raw is None else _decimal(fee_raw, "fee_usd")
    net = None if net_raw is None else _decimal(net_raw, "net_pnl_usd")
    if fee is not None and fee < 0:
        raise InsightError("fee_usd")
    if require_fees and (fee is None or net is None):
        raise InsightError("net_pnl_usd")
    if fee is not None and net is not None and abs((gross - fee) - net) > Decimal("0.0001"):
        raise InsightError("pnl_identity")
    qty_raw = row.get("qty")
    qty = None if qty_raw is None else _decimal(qty_raw, "qty")
    if qty is not None and qty <= 0:
        raise InsightError("qty")
    planned_raw = row.get("planned_loss_usd")
    planned = None if planned_raw is None else _decimal(planned_raw, "planned_loss_usd")
    if planned is not None and planned < 0:
        raise InsightError("planned_loss_usd")
    notional_raw = row.get("notional_usd")
    notional = None if notional_raw is None else _decimal(notional_raw, "notional_usd")
    if notional is not None and notional < 0:
        raise InsightError("notional_usd")
    krw_raw = row.get("net_pnl_krw")
    krw = None if krw_raw is None else _decimal(krw_raw, "net_pnl_krw")
    fx_raw = row.get("fx_krw")
    fx = None if fx_raw is None else _decimal(fx_raw, "fx_krw")
    if fx is not None and fx <= 0:
        raise InsightError("fx_krw")
    reasons = _reasons(row.get("exit_reasons"))
    score_raw = row.get("entry_score")
    score = None
    if score_raw not in (None, ""):
        score_number = _decimal(score_raw, "entry_score")
        if score_number < 0 or score_number > 100 or score_number != score_number.to_integral_value():
            raise InsightError("entry_score")
        score = int(score_number)
    return {
        "symbol": _symbol(row.get("symbol")),
        "exit_date": _optional_day(row.get("exit_date")),
        "qty": qty,
        "gross": gross,
        "fee": fee,
        "net": net,
        "krw": krw,
        "fx": fx,
        "reasons": reasons,
        "entry_score": score,
        "exit_class": _exit_class(reasons),
        "hold_days": _hold_days(row.get("hold_days")),
        "planned": planned,
        "notional": notional,
        "entry_signals": _reasons(row.get("entry_signals")),
    }


def parse_ledger(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise InsightError("ledger")
    if payload.get("schema") != SCHEMA:
        raise InsightError("schema")
    rows = payload.get("trades")
    if not isinstance(rows, list):
        raise InsightError("trades")
    if len(rows) > 5000:
        raise InsightError("trades")
    checked = payload.get("checked_at")
    checked_at = None
    if checked not in (None, ""):
        if not isinstance(checked, str):
            raise InsightError("checked_at")
        try:
            parsed = datetime.fromisoformat(checked)
        except ValueError as exc:
            raise InsightError("checked_at") from exc
        if parsed.tzinfo is None:
            raise InsightError("checked_at")
        checked_at = parsed
    trades = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise InsightError("trade")
        normalize_round_trip(row, require_fees=True)
        trades.append({key: row.get(key) for key in (
            "symbol", "exit_date", "qty", "gross_pnl_usd", "fee_usd", "net_pnl_usd",
            "net_pnl_krw", "fx_krw", "exit_reasons", "entry_signals", "hold_days",
            "planned_loss_usd", "notional_usd", "entry_score")})
    return {"checked_at": checked_at, "trades": trades}


def pair_fills(fills: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Match buy and sell fills per symbol, first in first out. Fees stay unknown.

    The second value is quantity that did not become a closed trade: buys still open
    and sells with no earlier buy.
    """
    lots: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    closed: list[dict[str, Any]] = []
    unmatched_sell = Decimal(0)
    ordered = sorted(
        (row for row in fills if isinstance(row, Mapping)),
        key=lambda row: str(row.get("at") or ""),
    )
    for row in ordered:
        side = row.get("side")
        if side not in ("buy", "sell"):
            continue
        try:
            symbol = _symbol(row.get("symbol"))
            qty = _decimal(row.get("qty"), "qty")
            price = _decimal(row.get("price"), "price")
        except InsightError:
            continue
        if qty <= 0 or price < 0:
            continue
        if side == "buy":
            lots[symbol].append({"qty": qty, "price": price, "at": str(row.get("at") or "")})
            continue
        remaining = qty
        while remaining > 0 and lots[symbol]:
            lot = lots[symbol][0]
            take = remaining if remaining < lot["qty"] else lot["qty"]
            gross = (price - lot["price"]) * take
            exit_at = str(row.get("at") or "")
            exit_date = exit_at[:10] if len(exit_at) >= 10 else None
            try:
                exit_date = _optional_day(exit_date)
            except InsightError:
                exit_date = None
            closed.append({
                "symbol": symbol,
                "exit_date": exit_date,
                "qty": _money(take),
                "gross_pnl_usd": _money(gross),
                "fee_usd": None,
                "net_pnl_usd": None,
                "exit_reasons": [],
                "entry_signals": [],
                "hold_days": None,
            })
            lot["qty"] -= take
            remaining -= take
            if lot["qty"] <= 0:
                lots[symbol].popleft()
        if remaining > 0:
            unmatched_sell += remaining
    open_buy = sum((lot["qty"] for queue in lots.values() for lot in queue), Decimal(0))
    return closed, {
        "open_buy_qty": _money(open_buy),
        "unmatched_sell_qty": _money(unmatched_sell),
    }


def _group(trades: Sequence[dict[str, Any]], key: str, order: Sequence[str], labels: Mapping[str, str], value_name: str) -> list[dict[str, Any]]:
    buckets = {name: [] for name in order}
    for trade in trades:
        buckets.setdefault(trade[key], []).append(trade)
    groups = []
    for name in order:
        rows = buckets.get(name) or []
        net = sum((row[value_name] for row in rows), Decimal(0))
        wins = sum(1 for row in rows if row[value_name] > 0)
        losses = sum(1 for row in rows if row[value_name] < 0)
        krw_values = [row["krw"] for row in rows]
        groups.append({
            "key": name,
            "label": labels[name],
            "count": len(rows),
            "wins": wins,
            "losses": losses,
            "net_usd": _money(net) if rows else 0.0,
            "net_krw": None if not rows or any(value is None for value in krw_values) else _money(sum(krw_values, Decimal(0)), KRW),
            "sample_limited": len(rows) < SAMPLE_FLOOR,
        })
    return groups


def _extreme_row(trade: dict[str, Any], fallback: Decimal | None) -> dict[str, Any]:
    amount, _tag = _krw_for(trade, trade["basis"], fallback)
    return {
        "symbol": trade["symbol"],
        "exit_date": trade["exit_date"],
        "exit_class": trade["exit_class"],
        "exit_label": EXIT_LABELS.get(trade["exit_class"], trade["exit_class"]),
        "net_usd": _money(trade["basis"]),
        "net_krw": None if amount is None else _money(amount, KRW),
    }


def _median(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _mean_hold(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    known = [row["hold_days"] for row in rows if row["hold_days"] is not None]
    if not known:
        return {"count": 0, "days": None}
    mean = sum((Decimal(value) for value in known), Decimal(0)) / Decimal(len(known))
    return {"count": len(known), "days": float(mean.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))}


def _losing_streak(rows: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Longest run of losing closes. A win or a scratch resets the run. Equal lengths keep the later run."""
    ordered = sorted(rows, key=lambda row: (row["exit_date"] or "", row["symbol"]))
    best = 0
    current = 0
    start = None
    span = None
    for row in ordered:
        if row["basis"] < 0:
            if current == 0:
                start = row["exit_date"]
            current += 1
            if current >= best:
                best = current
                span = (start, row["exit_date"])
        else:
            current = 0
    if best < 2 or span is None:
        return None
    return {"count": best, "from": span[0], "to": span[1]}


def _extremes(rows: Sequence[dict[str, Any]], fallback: Decimal | None, net: Decimal | None) -> dict[str, Any]:
    """One best and one worst closed trade. Ties break by exit date, then symbol."""
    if not rows:
        return {"best": None, "worst": None}
    ordered = sorted(rows, key=lambda row: (row["basis"], row["exit_date"] or "", row["symbol"]))
    worst = _extreme_row(ordered[0], fallback)
    if net is not None and net < 0 and ordered[0]["basis"] < 0:
        worst["share_of_abs_net_pct"] = _pct(abs(ordered[0]["basis"]), net)
    return {"best": _extreme_row(ordered[-1], fallback), "worst": worst}


def _trade_row(trade: dict[str, Any], basis: Decimal) -> dict[str, Any]:
    planned = trade["planned"]
    ratio = None
    if planned is not None and planned > 0 and basis < 0:
        ratio = float((abs(basis) / planned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return {
        "exit_date": trade["exit_date"],
        "symbol": trade["symbol"],
        "qty": None if trade["qty"] is None else _money(trade["qty"], Decimal("0.0001")),
        "gross_usd": _money(trade["gross"]),
        "fee_usd": None if trade["fee"] is None else _money(trade["fee"]),
        "net_usd": None if trade["net"] is None else _money(trade["net"]),
        "net_krw": None if trade["krw"] is None else _money(trade["krw"], KRW),
        "basis_usd": _money(basis),
        "reasons": list(trade["reasons"]),
        "entry_signals": list(trade["entry_signals"]),
        "hold_days": trade["hold_days"],
        "planned_loss_usd": None if planned is None else _money(planned),
        "actual_over_planned": ratio,
    }


def _krw_for(trade: dict[str, Any], basis: Decimal, fallback_fx: Decimal | None) -> tuple[Decimal | None, str]:
    if trade["krw"] is not None:
        return trade["krw"], "per_trade"
    fx = trade["fx"] or fallback_fx
    if fx is None:
        return None, "unavailable"
    return basis * fx, "fallback_fx" if trade["fx"] is None else "per_trade"


def _named_groups(trades: Sequence[dict[str, Any]], key_fn, label_fn) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        buckets[str(key_fn(trade))].append(trade)
    groups = []
    for key in sorted(buckets):
        rows = buckets[key]
        net = sum((row["basis"] for row in rows), Decimal(0))
        wins = sum(1 for row in rows if row["basis"] > 0)
        losses = sum(1 for row in rows if row["basis"] < 0)
        fees = sum((row["fee"] for row in rows), Decimal(0)) if all(row["fee"] is not None for row in rows) else None
        krw_values = [row["krw"] for row in rows]
        groups.append({
            "key": key,
            "label": label_fn(key),
            "count": len(rows),
            "wins": wins,
            "losses": losses,
            "net_usd": _money(net),
            "net_krw": None if any(value is None for value in krw_values) else _money(sum(krw_values, Decimal(0)), KRW),
            "fees_usd": None if fees is None else _money(fees),
            "win_rate_pct": _pct(Decimal(wins), Decimal(len(rows))),
            "sample_limited": len(rows) < SAMPLE_FLOOR,
        })
    return groups


SCORE_ORDER = ("s9_plus", "s7_8", "s5_6", "under_5", "unknown")
SCORE_LABELS = {
    "s9_plus": "9점 이상",
    "s7_8": "7~8점",
    "s5_6": "5~6점",
    "under_5": "5점 미만",
    "unknown": "점수 없음",
}


def _score_key(score: int | None) -> str:
    if score is None:
        return "unknown"
    if score >= 9:
        return "s9_plus"
    if score >= 7:
        return "s7_8"
    if score >= 5:
        return "s5_6"
    return "under_5"


def _entry_score_groups(trades: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if not any(trade["entry_score"] is not None for trade in trades):
        return []
    for trade in trades:
        trade["score_class"] = _score_key(trade["entry_score"])
    return _group(trades, "score_class", SCORE_ORDER, SCORE_LABELS, "basis")


def _entry_combo_groups(trades: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    tagged = [trade for trade in trades if trade["entry_signals"]]
    if not tagged:
        return []
    groups = _named_groups(
        [{**trade, "combo": ",".join(sorted(trade["entry_signals"]))} for trade in tagged],
        lambda row: row["combo"],
        lambda key: key.replace(",", ", "),
    )
    groups.sort(key=lambda row: (-row["count"], row["key"]))
    return groups


def _entry_signal_groups(trades: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    tagged = []
    for trade in trades:
        for signal in trade["entry_signals"]:
            tagged.append({**trade, "signal": signal})
    groups = _named_groups(tagged, lambda row: row["signal"], lambda key: key) if tagged else []
    groups.sort(key=lambda row: (-row["count"], row["key"]))
    return groups


def summarize_round_trips(
    trades: Sequence[dict[str, Any]],
    *,
    positions: Sequence[Mapping[str, Any]] | None = None,
    positions_known: bool = False,
    fx_krw: float | None = None,
    source: str = "ledger",
    checked_at: datetime | None = None,
    now: datetime | None = None,
    realized_stale: bool = False,
) -> dict[str, Any]:
    """Aggregate completed round trips. Empty input stays empty instead of a fake zero record."""
    if source not in ("ledger", "fills", "none"):
        raise InsightError("source")
    if not trades:
        return _empty(source, positions, positions_known, fx_krw, checked_at, realized_stale)
    normalized = [normalize_round_trip(row, require_fees=source == "ledger") for row in trades]
    fees_known = all(row["fee"] is not None and row["net"] is not None for row in normalized)
    basis_name = "net" if fees_known else "gross"
    for row in normalized:
        row["basis"] = row["net"] if fees_known else row["gross"]
    fallback = None if fx_krw is None else _decimal(fx_krw, "fx_krw")
    if fallback is not None and fallback <= 0:
        raise InsightError("fx_krw")
    dates = sorted(row["exit_date"] for row in normalized if row["exit_date"])
    count = len(normalized)
    wins = [row for row in normalized if row["basis"] > 0]
    losses = [row for row in normalized if row["basis"] < 0]
    scratches = count - len(wins) - len(losses)
    gross = sum((row["gross"] for row in normalized), Decimal(0))
    fees = sum((row["fee"] or Decimal(0) for row in normalized), Decimal(0)) if fees_known else None
    loss_fees = sum((row["fee"] or Decimal(0) for row in losses), Decimal(0)) if fees_known else None
    notionals = [row["notional"] for row in normalized]
    fee_rate = _pct(fees, sum(notionals, Decimal(0))) if fees_known and notionals and all(value is not None and value > 0 for value in notionals) else None
    net = sum((row["net"] or Decimal(0) for row in normalized), Decimal(0)) if fees_known else None
    basis_total = net if fees_known else gross
    krw_parts = []
    krw_tags = set()
    for row in normalized:
        amount, tag = _krw_for(row, row["basis"], fallback)
        krw_tags.add(tag)
        if amount is None:
            krw_parts = None
            break
        krw_parts.append(amount)
    if krw_parts is None:
        realized_krw = None
        krw_basis = "unavailable"
    else:
        realized_krw = _money(sum(krw_parts, Decimal(0)), KRW)
        krw_basis = "per_trade" if krw_tags == {"per_trade"} else "fallback_fx"
    fee_krw = None
    if fees_known and fallback is not None:
        fee_krw = _money(fees * fallback, KRW)
    unrealized, unrealized_status = _unrealized(positions or [], positions_known)
    unrealized_krw = None
    if unrealized is not None and fallback is not None:
        unrealized_krw = _money(_decimal(unrealized, "unrealized") * fallback, KRW)
    exit_groups = _group(normalized, "exit_class", EXIT_ORDER, EXIT_LABELS, "basis")
    for row in normalized:
        row["hold_class"] = _hold_bucket(row["hold_days"])
    hold_groups = _group(normalized, "hold_class", HOLD_ORDER, HOLD_LABELS, "basis")
    stops = [row for row in normalized if row["exit_class"] == "stop"]
    trailing = [row for row in normalized if row["exit_class"] == "trailing"]
    ordered_stops = sorted(stops, key=lambda row: (row["exit_date"] or "", row["symbol"]), reverse=True)
    avg_win = sum((row["basis"] for row in wins), Decimal(0)) / len(wins) if wins else None
    avg_loss = sum((row["basis"] for row in losses), Decimal(0)) / len(losses) if losses else None
    payoff = None
    if avg_win is not None and avg_loss is not None and avg_loss != 0:
        payoff = float((avg_win / abs(avg_loss)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    win_total = sum((row["basis"] for row in wins), Decimal(0))
    loss_total = sum((row["basis"] for row in losses), Decimal(0))
    profit_factor = None
    if loss_total < 0:
        profit_factor = float((win_total / abs(loss_total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    gross_win = _money(win_total) if wins else None
    gross_loss = _money(loss_total) if losses else None
    checked_text = checked_at.isoformat() if checked_at else None
    result = {
        "status": "ok",
        "schema": SCHEMA if source == "ledger" else None,
        "source": source,
        "file": "pnl_ledger.json" if source == "ledger" else None,
        "stale": bool(realized_stale),
        "realized_stale": bool(realized_stale),
        "unrealized_stale": not positions_known,
        "checked_at": checked_text,
        "fx_krw": None if fallback is None else _money(fallback, Decimal("0.01")),
        "krw_basis": krw_basis,
        "pnl_basis": "net" if fees_known else "gross_before_fees",
        "fees_known": fees_known,
        "sample_limited": count < SAMPLE_FLOOR,
        "period_from": dates[0] if dates else None,
        "period_to": dates[-1] if dates else None,
        "count": count,
        "wins": len(wins),
        "losses": len(losses),
        "scratches": scratches,
        "win_rate_pct": _pct(Decimal(len(wins)), Decimal(count)),
        "avg_win_usd": None if avg_win is None else _money(avg_win),
        "avg_loss_usd": None if avg_loss is None else _money(avg_loss),
        "avg_win_krw": None if not wins or any(row["krw"] is None for row in wins) else _money(sum((row["krw"] for row in wins), Decimal(0)) / Decimal(len(wins)), KRW),
        "avg_loss_krw": None if not losses or any(row["krw"] is None for row in losses) else _money(sum((row["krw"] for row in losses), Decimal(0)) / Decimal(len(losses)), KRW),
        "payoff_ratio": payoff,
        "profit_factor": profit_factor,
        "gross_win_usd": gross_win,
        "gross_loss_usd": gross_loss,
        "expectancy_usd": _money(basis_total / Decimal(count)),
        "expectancy_krw": None if any(row["krw"] is None for row in normalized) else _money(sum((row["krw"] for row in normalized), Decimal(0)) / Decimal(count), KRW),
        "median_usd": _money(_median([row["basis"] for row in normalized])),
        "median_krw": None if any(row["krw"] is None for row in normalized) else _money(_median([row["krw"] for row in normalized]), KRW),
        "realized_usd": _money(basis_total) if fees_known else None,
        "gross_usd": _money(gross),
        "realized_krw": realized_krw if fees_known else None,
        "fees_usd": None if fees is None else _money(fees),
        "avg_fee_usd": None if fees is None else _money(fees / Decimal(count)),
        "loss_fees_usd": None if loss_fees is None else _money(loss_fees),
        "loss_fee_share_pct": None if loss_fees is None or not fees else _pct(loss_fees, fees),
        "fees_krw": fee_krw,
        "fee_share_of_abs_net_pct": None if not fees_known or net == 0 else _pct(fees, net),
        "fee_share_of_abs_gross_pct": None if not fees_known or gross == 0 else _pct(fees, gross),
        "fee_rate_of_notional_pct": fee_rate,
        "unrealized_usd": unrealized,
        "unrealized_krw": unrealized_krw,
        "unrealized_status": unrealized_status,
        "positions_count": 0 if not positions_known else len(list(positions or [])),
        "exit_groups": exit_groups,
        "hold_groups": hold_groups,
        "months": sorted(
            _named_groups(normalized, lambda row: (row["exit_date"] or "")[:7] or "unknown", lambda key: "월 없음" if key == "unknown" else key),
            key=lambda row: (row["key"] == "unknown", row["key"]),
        ),
        "symbols": sorted(
            _named_groups(normalized, lambda row: row["symbol"], lambda key: key),
            key=lambda row: (row["net_usd"], row["key"]),
        ),
        "entry_signals": _entry_signal_groups(normalized),
        "entry_combinations": _entry_combo_groups(normalized),
        "entry_scores": _entry_score_groups(normalized),
        "stops": _side_summary(stops, ordered_stops),
        "trailing": _side_summary(trailing, trailing),
        "extremes": _extremes(normalized, fallback, net if fees_known else None),
        "losing_streak": _losing_streak(normalized),
        "win_hold": _mean_hold(wins),
        "loss_hold": _mean_hold(losses),
        "message": _source_message(source, fees_known),
    }
    result["callouts"] = _callouts(result)
    return result


def _plan_compare(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    ratios = []
    for row in rows:
        planned = row["planned"]
        if planned is not None and planned > 0 and row["basis"] < 0:
            ratios.append(abs(row["basis"]) / planned)
    if not ratios:
        return {"compared_with_plan": 0, "worse_than_plan": 0, "mean_actual_over_planned": None}
    mean = sum(ratios, Decimal(0)) / Decimal(len(ratios))
    return {
        "compared_with_plan": len(ratios),
        "worse_than_plan": sum(1 for ratio in ratios if ratio > 1),
        "mean_actual_over_planned": float(mean.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
    }


def _side_summary(rows: Sequence[dict[str, Any]], ordered: Sequence[dict[str, Any]]) -> dict[str, Any]:
    net = sum((row["basis"] for row in rows), Decimal(0))
    wins = sum(1 for row in rows if row["basis"] > 0)
    losses = sum(1 for row in rows if row["basis"] < 0)
    fees = sum((row["fee"] for row in rows), Decimal(0)) if rows and all(row["fee"] is not None for row in rows) else None
    return {
        "count": len(rows),
        "wins": wins,
        "losses": losses,
        "net_usd": _money(net) if rows else 0.0,
        "fee_usd": None if fees is None else _money(fees),
        "fee_share_of_abs_net_pct": None if fees is None else _pct(fees, net),
        "all_losses": bool(rows) and wins == 0 and losses == len(rows),
        "all_wins": bool(rows) and losses == 0 and wins == len(rows),
        "sample_limited": len(rows) < SAMPLE_FLOOR,
        **_plan_compare(rows),
        "trades": [_trade_row(row, row["basis"]) for row in ordered],
    }


def _unrealized(positions: Sequence[Mapping[str, Any]], known: bool) -> tuple[float | None, str]:
    if not known:
        return None, "unavailable"
    if not positions:
        return 0.0, "flat"
    total = Decimal(0)
    for position in positions:
        if not isinstance(position, Mapping):
            raise InsightError("position")
        total += _decimal(position.get("pnl"), "position_pnl")
    return _money(total), "known"


def _source_message(source: str, fees_known: bool) -> str:
    if source == "fills" or not fees_known:
        return "최근 체결을 선입선출로 맞춘 수수료 전 손익입니다. 순손익과 청산 사유는 실현손익 장부가 있어야 합니다."
    return "실현손익 장부의 완결 거래입니다. 순손익은 매도금액에서 매수금액과 수수료를 뺀 값입니다."


def _callouts(result: dict[str, Any]) -> list[dict[str, str]]:
    notes = []
    count = result["count"]
    if count < SAMPLE_FLOOR:
        notes.append({
            "code": "small_sample",
            "text": f"완결 거래 {count}건으로 10건 미만입니다. 경향만 보고 결론으로 쓰지 마세요.",
        })
    else:
        notes.append({
            "code": "sample_size",
            "text": f"완결 거래 {count}건입니다. 10건 미만인 청산 그룹은 표본 부족입니다.",
        })
    loss_fee_share = result.get("loss_fee_share_pct")
    if result["fees_known"] and loss_fee_share is not None and loss_fee_share >= 50 and (result["realized_usd"] or 0) < 0:
        notes.append({
            "code": "loss_fee_share",
            "text": f"손실 거래의 수수료 {result['loss_fees_usd']} USD는 전체 수수료의 {loss_fee_share}%입니다.",
        })
    share = result["fee_share_of_abs_net_pct"]
    if result["fees_known"] and share is not None and (result["realized_usd"] or 0) < 0:
        notes.append({
            "code": "fee_share_of_loss",
            "text": f"수수료 {result['fees_usd']} USD는 순손실 절대값의 {share}%입니다.",
        })
        if share > 100:
            notes.append({
                "code": "fees_exceed_loss",
                "text": f"수수료 {result['fees_usd']} USD가 순손실 절대값보다 큽니다.",
            })
    stops = result["stops"]
    if stops.get("compared_with_plan"):
        notes.append({
            "code": "stop_versus_plan",
            "text": (
                f"손절 {stops['compared_with_plan']}건 중 계획보다 더 잃은 거래는 {stops['worse_than_plan']}건이고, "
                f"평균 실제/계획은 {stops['mean_actual_over_planned']}입니다."
            ),
        })
    if stops["count"] and stops["all_losses"]:
        notes.append({
            "code": "stops_all_losses",
            "text": f"손절 청산 {stops['count']}건은 모두 손실이고 합계 {stops['net_usd']} USD입니다.",
        })
    trailing = result["trailing"]
    if trailing["count"] and trailing["all_wins"]:
        notes.append({
            "code": "trailing_all_wins",
            "text": f"트레일링 이익보호 {trailing['count']}건은 모두 이익이고 합계 {trailing['net_usd']} USD입니다.",
        })
    signals = [group for group in result.get("entry_signals") or [] if group["count"]]
    if signals:
        best_signal = max(signals, key=lambda group: group["net_usd"])
        if best_signal["net_usd"] > 0:
            notes.append({
                "code": "best_signal",
                "text": (
                    f"진입 신호 {best_signal['label']} {best_signal['count']}건의 순손익은 "
                    f"{best_signal['net_usd']} USD입니다. 한 거래가 여러 신호에 들어갈 수 있습니다."
                ),
            })
    symbols = [group for group in result.get("symbols") or [] if group["count"]]
    if len(symbols) > 1:
        best = max(symbols, key=lambda group: group["net_usd"])
        if best["net_usd"] > 0:
            notes.append({
                "code": "best_symbol",
                "text": f"{best['label']} 순손익이 {best['net_usd']} USD로 가장 높습니다.",
            })
        worst_symbol = min(symbols, key=lambda group: group["net_usd"])
        if worst_symbol["net_usd"] < 0:
            notes.append({
                "code": "worst_symbol",
                "text": f"{worst_symbol['label']} 순손익이 {worst_symbol['net_usd']} USD로 가장 낮습니다.",
            })
    months = [group for group in result.get("months") or [] if group["count"]]
    if len(months) > 1:
        worst = min(months, key=lambda group: group["net_usd"])
        notes.append({
            "code": "worst_month",
            "text": f"{worst['label']} 순손익이 {worst['net_usd']} USD로 가장 낮습니다.",
        })
    worst_trade = (result.get("extremes") or {}).get("worst") or {}
    share = worst_trade.get("share_of_abs_net_pct")
    if share is not None and (worst_trade.get("net_usd") or 0) < 0:
        notes.append({
            "code": "worst_trade",
            "text": (
                f"{worst_trade['symbol']} 한 건({worst_trade['exit_date']})이 "
                f"순손실 절대값의 {share}%입니다."
            ),
        })
    streak = result.get("losing_streak")
    if streak and streak["count"] >= 3:
        notes.append({
            "code": "longest_losing_streak",
            "text": f"가장 긴 연속 손실은 {streak['count']}건({streak['from']}~{streak['to']})입니다.",
        })
    same_day = next(group for group in result["hold_groups"] if group["key"] == "same_day")
    if same_day["count"] and same_day["losses"] == same_day["count"]:
        notes.append({
            "code": "same_day_all_losses",
            "text": f"당일 청산 {same_day['count']}건은 모두 손실입니다.",
        })
    realized = result.get("realized_usd")
    stop_net = result["stops"].get("net_usd")
    if realized is not None and realized < 0 and result["stops"]["count"] and stop_net is not None and stop_net < 0 and abs(stop_net) > abs(realized):
        covered = _pct(abs(Decimal(str(stop_net))) - abs(Decimal(str(realized))), Decimal(str(stop_net)))
        notes.append({
            "code": "stops_exceed_net_loss",
            "text": (
                f"손절 합계 {stop_net} USD는 순손실 {realized} USD보다 큽니다. "
                f"다른 청산이 손절 합계의 {covered}%를 메웠습니다."
            ),
        })
    order = (
        "fee_share_of_loss", "fees_exceed_loss", "stops_all_losses", "trailing_all_wins", "same_day_all_losses",
        "stops_exceed_net_loss", "longest_losing_streak", "loss_fee_share",
        "stop_versus_plan", "sample_size", "small_sample", "best_signal", "best_symbol",
        "worst_symbol", "worst_trade", "worst_month",
    )
    rank = {code: index for index, code in enumerate(order)}
    notes.sort(key=lambda note: rank.get(note["code"], len(order)))
    return notes


def _empty(source, positions, positions_known, fx_krw, checked_at, realized_stale) -> dict[str, Any]:
    unrealized, unrealized_status = _unrealized(positions or [], positions_known)
    fallback = None if fx_krw is None else _decimal(fx_krw, "fx_krw")
    unrealized_krw = None
    if unrealized is not None and fallback is not None:
        unrealized_krw = _money(_decimal(unrealized, "unrealized") * fallback, KRW)
    return {
        "status": "empty",
        "source": "none" if source == "none" else source,
        "file": None,
        "stale": bool(realized_stale),
        "realized_stale": bool(realized_stale),
        "unrealized_stale": not positions_known,
        "checked_at": checked_at.isoformat() if checked_at else None,
        "fx_krw": None if fallback is None else _money(fallback, Decimal("0.01")),
        "krw_basis": "unavailable",
        "pnl_basis": None,
        "fees_known": False,
        "sample_limited": True,
        "count": 0,
        "wins": 0,
        "losses": 0,
        "scratches": 0,
        "win_rate_pct": None,
        "avg_win_usd": None,
        "avg_loss_usd": None,
        "avg_win_krw": None,
        "avg_loss_krw": None,
        "payoff_ratio": None,
        "profit_factor": None,
        "gross_win_usd": None,
        "gross_loss_usd": None,
        "expectancy_usd": None,
        "expectancy_krw": None,
        "median_usd": None,
        "median_krw": None,
        "realized_usd": None,
        "gross_usd": None,
        "realized_krw": None,
        "fees_usd": None,
        "avg_fee_usd": None,
        "loss_fees_usd": None,
        "loss_fee_share_pct": None,
        "fees_krw": None,
        "fee_share_of_abs_net_pct": None,
        "fee_share_of_abs_gross_pct": None,
        "fee_rate_of_notional_pct": None,
        "unrealized_usd": unrealized,
        "unrealized_krw": unrealized_krw,
        "unrealized_status": unrealized_status,
        "positions_count": 0 if not positions_known else len(list(positions or [])),
        "exit_groups": [],
        "hold_groups": [],
        "stops": {"count": 0, "wins": 0, "losses": 0, "net_usd": 0.0, "all_losses": False, "all_wins": False, "sample_limited": True, "trades": []},
        "trailing": {"count": 0, "wins": 0, "losses": 0, "net_usd": 0.0, "all_losses": False, "all_wins": False, "sample_limited": True, "trades": []},
        "extremes": {"best": None, "worst": None},
        "losing_streak": None,
        "win_hold": {"count": 0, "days": None},
        "loss_hold": {"count": 0, "days": None},
        "callouts": [],
        "message": "상태 폴더의 pnl_ledger.json이 없고, 맞출 수 있는 완결 체결도 없습니다. 손익을 0으로 만들지 않습니다.",
    }


def ledger_is_stale(checked_at: datetime | None, now: datetime | None) -> bool:
    if checked_at is None or now is None or checked_at.tzinfo is None or now.tzinfo is None:
        return True
    age = now - checked_at
    return age < timedelta(0) or age > LEDGER_STALE_AFTER


def resolve_under(root: Path, name: str) -> Path | None:
    if "/" in name or "\\" in name or name.startswith("."):
        raise InsightError("path")
    base = Path(root).resolve()
    lexical = base / name
    if not lexical.exists():
        return None
    candidate = lexical.resolve()
    if not candidate.is_file() or not candidate.is_relative_to(base):
        raise InsightError("path")
    return candidate


def first_named_file(roots: Sequence[Path], names: Sequence[str]) -> Path | None:
    for root in roots:
        for name in names:
            found = resolve_under(Path(root), name)
            if found is not None:
                return found
    return None


def read_json(path: Path) -> Any:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise InsightError("unreadable") from exc
    if size > MAX_LEDGER_BYTES:
        raise InsightError("too_large")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InsightError("unreadable") from exc
    if len(text.encode("utf-8")) > MAX_LEDGER_BYTES:
        raise InsightError("too_large")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise InsightError("json") from exc


def error_document(code: str, positions, positions_known: bool, fx_krw) -> dict[str, Any]:
    body = _empty("none", positions, positions_known, fx_krw, None, True)
    body["status"] = "error"
    body["detail"] = code
    body["message"] = "실현손익 장부를 읽지 못했습니다. 형식 또는 파일을 확인해 주세요."
    return body


def performance_document(
    roots: Sequence[Path],
    *,
    positions: Sequence[Mapping[str, Any]] | None = None,
    positions_known: bool = False,
    fx_krw: float | None = None,
    fills: Sequence[Mapping[str, Any]] | None = None,
    fills_stale: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read a local ledger if one is present. Otherwise pair fills already in memory."""
    try:
        path = first_named_file(roots, LEDGER_NAMES)
    except InsightError as exc:
        return error_document(exc.code, positions, positions_known, fx_krw)
    if path is not None:
        try:
            parsed = parse_ledger(read_json(path))
        except InsightError as exc:
            return error_document(exc.code, positions, positions_known, fx_krw)
        result = summarize_round_trips(
            parsed["trades"],
            positions=positions,
            positions_known=positions_known,
            fx_krw=fx_krw,
            source="ledger",
            checked_at=parsed["checked_at"],
            now=now,
            realized_stale=ledger_is_stale(parsed["checked_at"], now),
        )
        result["file"] = path.name
        return result
    closed, remainder = pair_fills(fills or [])
    if closed:
        result = summarize_round_trips(
            closed,
            positions=positions,
            positions_known=positions_known,
            fx_krw=fx_krw,
            source="fills",
            checked_at=None,
            now=now,
            realized_stale=fills_stale,
        )
        notes = []
        if remainder["open_buy_qty"]:
            notes.append(f"남은 매수 {remainder['open_buy_qty']}")
        if remainder["unmatched_sell_qty"]:
            notes.append(f"맞추지 못한 매도 {remainder['unmatched_sell_qty']}")
        if notes:
            result["open_buy_qty"] = remainder["open_buy_qty"]
            result["unmatched_sell_qty"] = remainder["unmatched_sell_qty"]
            result["message"] += " 완결로 세지 않은 수량: " + ", ".join(notes) + "."
        return result
    return summarize_round_trips(
        [],
        positions=positions,
        positions_known=positions_known,
        fx_krw=fx_krw,
        source="none",
        now=now,
        realized_stale=False,
    )


def _optional_count(payload: Mapping[str, Any], key: str) -> int | None:
    if key not in payload or payload[key] is None:
        return None
    number = _decimal(payload[key], key)
    if number < 0 or number != number.to_integral_value():
        raise InsightError(key)
    return int(number)


def _optional_money(payload: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key in payload and payload[key] is not None:
            return _money(_decimal(payload[key], key))
    return None


def _optional_label(payload: Mapping[str, Any], key: str, limit: int) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    return _text(value, key, limit=limit)


def _run_fee_share(payload: Mapping[str, Any]) -> float | None:
    fees = payload.get("fees_usd")
    if fees is None:
        return None
    realized = None
    for key in ("realized_pnl", "realized_pnl_usd"):
        if payload.get(key) is not None:
            realized = _decimal(payload[key], key)
            break
    if realized is None:
        return None
    return _pct(_decimal(fees, "fees_usd"), realized)


def normalize_run(payload: Mapping[str, Any], label: str) -> dict[str, Any]:
    """Keep the public fields of an AI Agent Lens paper report or the same shape for a backtest."""
    if not isinstance(payload, Mapping):
        raise InsightError("report")
    if label not in ("paper", "backtest"):
        raise InsightError("label")
    trades = _optional_count(payload, "trades")
    wins = _optional_count(payload, "wins")
    losses = _optional_count(payload, "losses")
    scratches = _optional_count(payload, "scratches")
    win_rate = payload.get("win_rate")
    win_rate_pct = None
    if win_rate is not None:
        rate = _decimal(win_rate, "win_rate")
        if rate < 0 or rate > 1:
            raise InsightError("win_rate")
        win_rate_pct = float((rate * Decimal(100)).quantize(PCT, rounding=ROUND_HALF_UP))
    elif trades and wins is not None:
        win_rate_pct = _pct(Decimal(wins), Decimal(trades))
    drawdown_pct = payload.get("max_drawdown_pct")
    drawdown_pct_value = None
    if drawdown_pct is not None:
        drawdown_pct_value = float(_decimal(drawdown_pct, "max_drawdown_pct").quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    touched = payload.get("live_trading_touched")
    if touched is not None and not isinstance(touched, bool):
        raise InsightError("live_trading_touched")
    closed_only = payload.get("closed_bars_only")
    if closed_only is not None and not isinstance(closed_only, bool):
        raise InsightError("closed_bars_only")
    submitted = _optional_count(payload, "submitted_orders")
    stage = _optional_count(payload, "stage")
    warnings = []
    if touched is True or (submitted or 0) > 0:
        warnings.append("이 기록은 실주문 표시가 있습니다. 화면은 읽기만 하고 주문을 만들지 않습니다.")
    if stage not in (None, 1):
        warnings.append("이 기록의 단계는 1이 아닙니다. 화면은 저장된 숫자만 보여주고 그 단계를 실행하지 않습니다.")
    warning = " ".join(warnings) or None
    return {
        "status": "ok",
        "label": label,
        "stage": stage,
        "symbol": _optional_label(payload, "symbol", 16),
        "timeframe": _optional_label(payload, "timeframe", 16),
        "bars": _optional_count(payload, "bars"),
        "setups": _optional_count(payload, "setups"),
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "scratches": scratches,
        "open_positions": _optional_count(payload, "open_positions"),
        "win_rate_pct": win_rate_pct,
        "realized_pnl_usd": _optional_money(payload, "realized_pnl", "realized_pnl_usd"),
        "fees_usd": _optional_money(payload, "fees_usd"),
        "fee_share_of_abs_pnl_pct": _run_fee_share(payload),
        "total_pnl_usd": _optional_money(payload, "total_pnl", "total_pnl_usd"),
        "ending_equity_usd": _optional_money(payload, "ending_equity", "ending_equity_usd"),
        "max_drawdown_usd": _optional_money(payload, "max_drawdown", "max_drawdown_usd"),
        "max_drawdown_pct": drawdown_pct_value,
        "approve_count": _optional_count(payload, "approve_count"),
        "veto_count": _optional_count(payload, "veto_count"),
        "reduce_size_count": _optional_count(payload, "reduce_size_count"),
        "halt_rejections": _optional_count(payload, "halt_rejections"),
        "submitted_orders": submitted,
        "live_trading_touched": touched,
        "closed_bars_only": closed_only,
        "warning": warning,
    }


def _load_run(path: Path | None, label: str) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        run = normalize_run(read_json(path), label)
    except InsightError as exc:
        return {
            "status": "error",
            "label": label,
            "detail": exc.code,
            "file": path.name,
            "message": "저장된 결과 형식을 확인하지 못했습니다.",
        }
    run["file"] = path.name
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        modified = None
    if modified is not None:
        run["file_mtime"] = modified.isoformat()
    return run


def _delta(paper: Mapping[str, Any] | None, backtest: Mapping[str, Any] | None) -> dict[str, float] | None:
    if not paper or not backtest or paper.get("status") != "ok" or backtest.get("status") != "ok":
        return None
    delta: dict[str, float] = {}
    if paper.get("realized_pnl_usd") is not None and backtest.get("realized_pnl_usd") is not None:
        delta["realized_pnl_usd"] = _money(_decimal(paper["realized_pnl_usd"], "realized_pnl") - _decimal(backtest["realized_pnl_usd"], "realized_pnl"))
    if paper.get("win_rate_pct") is not None and backtest.get("win_rate_pct") is not None:
        delta["win_rate_pct"] = float(
            (_decimal(paper["win_rate_pct"], "win_rate") - _decimal(backtest["win_rate_pct"], "win_rate")).quantize(PCT, rounding=ROUND_HALF_UP)
        )
    if paper.get("max_drawdown_usd") is not None and backtest.get("max_drawdown_usd") is not None:
        delta["max_drawdown_usd"] = _money(_decimal(paper["max_drawdown_usd"], "max_drawdown") - _decimal(backtest["max_drawdown_usd"], "max_drawdown"))
    if paper.get("fees_usd") is not None and backtest.get("fees_usd") is not None:
        delta["fees_usd"] = _money(_decimal(paper["fees_usd"], "fees_usd") - _decimal(backtest["fees_usd"], "fees_usd"))
    if paper.get("ending_equity_usd") is not None and backtest.get("ending_equity_usd") is not None:
        delta["ending_equity_usd"] = _money(
            _decimal(paper["ending_equity_usd"], "ending_equity") - _decimal(backtest["ending_equity_usd"], "ending_equity")
        )
    return delta or None


def comparison_document(roots: Sequence[Path]) -> dict[str, Any]:
    """Read saved paper and backtest reports. This does not run either simulation."""
    try:
        paper_path = first_named_file(roots, PAPER_NAMES)
        backtest_path = first_named_file(roots, BACKTEST_NAMES)
    except InsightError as exc:
        return {
            "status": "error", "detail": exc.code, "paper": None, "backtest": None, "delta": None,
            "message": "비교 결과 파일을 읽지 못했습니다.",
        }
    paper = _load_run(paper_path, "paper")
    backtest = _load_run(backtest_path, "backtest")
    broken = [side for side in (paper, backtest) if side and side.get("status") == "error"]
    if paper is None and backtest is None:
        status = "empty"
        message = "저장된 페이퍼·백테스트 결과가 없습니다. 결과를 만들어 표시하지 않습니다."
    elif broken:
        status = "error"
        message = "저장된 결과 중 형식이 맞지 않는 파일이 있습니다."
    elif paper is None or backtest is None:
        status = "partial"
        message = "한쪽 결과만 있습니다. 없는 쪽을 0으로 채우지 않습니다."
    else:
        status = "ok"
        message = "저장된 페이퍼 결과와 백테스트 결과를 나란히 봅니다. 다시 계산하지 않습니다."
    return {
        "status": status,
        "message": message,
        "paper": paper,
        "backtest": backtest,
        "delta": _delta(paper, backtest),
    }
