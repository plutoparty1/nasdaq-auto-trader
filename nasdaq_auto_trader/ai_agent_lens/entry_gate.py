"""Pre-entry gate that can only veto or shrink an already proposed buy.

The gate builds a closed-bar ``ai-agent-lens/v1`` packet, scores the five
factors, runs the Bull vs Bear debate, applies the four hard kill-switches,
and appends an external JSONL journal row. It does not import a broker and it
does not submit, enlarge, or create an order. A disabled gate returns without
reading bars or writing the journal.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from math import isfinite
from pathlib import Path
from typing import Any

from ..config import AiAgentLensSettings
from ..models import Bar
from .clock import parse_bar_time, timeframe_seconds
from .debate import DebateResult, LensReviewer, verify_setup
from .guards import (
    KillSwitchConfigError,
    KillSwitchMonitor,
)
from .journal import TradeJournal
from .packet import SCHEMA, AiAgentLens, LensConfig, LensDataError


_VERDICT_MULTIPLIER = {"APPROVE": 1.0, "REDUCE_SIZE": 0.5, "VETO": 0.0}
_TIMEFRAME_ALIASES = {
    "1DAY": "D",
    "DAY": "D",
    "1D": "D",
    "D": "D",
    "1HOUR": "60",
    "60MIN": "60",
}


@dataclass(frozen=True, slots=True)
class EntryLensFacts:
    """Observations the entry path already has. Missing values are not invented."""

    equity_day: str | None = None
    equity: float | None = None
    closed_trade_pnl: float | None = None
    slippage_pct: float | None = None
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class EntryLensHooks:
    """Closed bars and sticky kill-switch state for one enabled entry path."""

    bars_for: Callable[[str], tuple[Sequence[Bar], Sequence[Bar] | None]] | None = None
    monitor: KillSwitchMonitor | None = None
    facts: EntryLensFacts | None = None
    journal_path: Path | None = None
    config_error: str = ""


@dataclass(frozen=True, slots=True)
class EntryLensDecision:
    """What the caller may do with an order that already exists.

    ``engaged`` is false when the gate is off or the order is not an entry.
    ``quantity`` and ``notional`` stay ``None`` when the proposed size must be
    left unchanged. A returned size is never larger than the proposal.
    """

    engaged: bool
    allowed: bool
    quantity: float | None
    notional: float | None
    reason: str
    verdict: str | None = None
    kill_switch: str | None = None


def evaluate_entry(
    settings: AiAgentLensSettings,
    *,
    side: str,
    quantity: float | None,
    notional: float | None,
    bars: Sequence[Bar],
    htf_bars: Sequence[Bar] | None = None,
    symbol: str,
    timeframe: str,
    facts: EntryLensFacts | None = None,
    monitor: KillSwitchMonitor | None = None,
    journal_path: Path | None = None,
    reviewer: LensReviewer | None = None,
) -> EntryLensDecision:
    """Return a veto, a smaller size, or an unchanged approval."""

    if not settings.enabled:
        return _passthrough("lens_disabled")
    if side != "buy":
        return _passthrough("lens_not_an_entry")
    try:
        active = monitor or KillSwitchMonitor(
            float(settings.daily_loss_limit_pct),
            float(settings.max_slippage_pct),
        )
    except (KillSwitchConfigError, TypeError, ValueError):
        return _block("lens_kill_switch_config_invalid")
    observed = facts or EntryLensFacts()
    try:
        chart = _lens_timeframe(settings.chart_timeframe, timeframe)
        higher = _lens_timeframe(settings.htf_timeframe, "240")
    except (TypeError, ValueError):
        return _journal_or_block(
            journal_path,
            _block("lens_timeframe_invalid"),
            symbol,
            None,
            quantity,
            notional,
        )
    try:
        closed = _closed_bars(bars, observed.as_of)
    except (TypeError, ValueError):
        return _journal_or_block(
            journal_path,
            _block("lens_market_data_invalid"),
            symbol,
            None,
            quantity,
            notional,
        )
    if not closed:
        return _journal_or_block(
            journal_path,
            _block("lens_closed_bars_required"),
            symbol,
            None,
            quantity,
            notional,
        )
    if observed.as_of is None:
        return _journal_or_block(
            journal_path,
            _block("lens_as_of_required"),
            symbol,
            None,
            quantity,
            notional,
        )
    stamp = _stamp(observed.as_of)
    _observe_facts(active, observed, stamp)
    if len(closed) >= 2:
        active.observe_bar_gap(
            parse_bar_time(closed[-2].timestamp),
            parse_bar_time(closed[-1].timestamp),
            chart,
            stamp,
        )
    active.observe_as_of(
        parse_bar_time(closed[-1].timestamp),
        _aware(observed.as_of),
        chart,
        stamp,
    )
    if active.halted:
        code = active.events[-1].code if active.events else "kill_switch"
        return _journal_or_block(
            journal_path,
            _block(f"lens_kill_switch:{code}", kill_switch=code),
            symbol,
            None,
            quantity,
            notional,
            active,
        )
    try:
        threshold = int(settings.score_threshold)
        lens = AiAgentLens(
            LensConfig(
                score_threshold=threshold,
                block_high_volatility=settings.block_high_volatility,
                htf_timeframe=higher,
                chart_timeframe=chart,
                exchange="NASDAQ",
            )
        )
        packets = lens.packets(closed, htf_bars)
    except (LensDataError, TypeError, ValueError):
        return _journal_or_block(
            journal_path,
            _block("lens_market_data_invalid"),
            symbol,
            None,
            quantity,
            notional,
            active,
        )
    if not packets:
        return _journal_or_block(
            journal_path,
            _block("lens_closed_bars_required"),
            symbol,
            None,
            quantity,
            notional,
            active,
        )
    packet = packets[-1]
    try:
        debate = verify_setup(packet, reviewer)
    except (TypeError, ValueError):
        return _journal_or_block(
            journal_path,
            _block("lens_debate_invalid"),
            symbol,
            packet,
            quantity,
            notional,
            active,
        )
    decision = _decision_from_debate(debate, quantity, notional)
    return _journal_or_block(
        journal_path,
        decision,
        symbol,
        packet,
        quantity,
        notional,
        active,
    )


def _decision_from_debate(
    debate: DebateResult,
    quantity: float | None,
    notional: float | None,
) -> EntryLensDecision:
    multiplier = _accepted_multiplier(debate)
    verdict = debate.verdict if debate.verdict in _VERDICT_MULTIPLIER else "VETO"
    if multiplier <= 0 or verdict == "VETO":
        return _block("lens_veto", verdict="VETO")
    if multiplier >= 1:
        return EntryLensDecision(
            True,
            True,
            None,
            None,
            "lens_approve",
            "APPROVE",
        )
    if quantity is not None:
        whole = _whole_shares(quantity)
        reduced = _whole_shares(Decimal(whole) * Decimal(str(multiplier)))
        if whole < 1 or reduced < 1 or reduced >= whole:
            return _block("lens_reduce_size_below_one_share", verdict="REDUCE_SIZE")
        return EntryLensDecision(
            True,
            True,
            float(reduced),
            None,
            "lens_reduce_size",
            "REDUCE_SIZE",
        )
    if notional is not None:
        reduced_notional = _reduced_notional(notional, multiplier)
        if reduced_notional is None:
            return _block("lens_reduce_size_below_one_share", verdict="REDUCE_SIZE")
        return EntryLensDecision(
            True,
            True,
            None,
            reduced_notional,
            "lens_reduce_size",
            "REDUCE_SIZE",
        )
    return _block("lens_reduce_size_below_one_share", verdict="REDUCE_SIZE")


def _accepted_multiplier(debate: DebateResult) -> float:
    canonical = _VERDICT_MULTIPLIER.get(debate.verdict, 0.0)
    reported = debate.size_multiplier
    if isinstance(reported, bool) or not isinstance(reported, (int, float)):
        reported_value = 0.0
    else:
        reported_value = float(reported)
    if not isfinite(reported_value) or reported_value < 0:
        reported_value = 0.0
    return min(reported_value, canonical, 1.0)


def _passthrough(reason: str) -> EntryLensDecision:
    return EntryLensDecision(False, True, None, None, reason)


def _block(
    reason: str,
    *,
    verdict: str | None = None,
    kill_switch: str | None = None,
) -> EntryLensDecision:
    return EntryLensDecision(True, False, 0.0, None, reason, verdict, kill_switch)


def _journal_or_block(
    journal_path: Path | None,
    decision: EntryLensDecision,
    symbol: str,
    packet: Mapping[str, Any] | None,
    quantity: float | None,
    notional: float | None,
    monitor: KillSwitchMonitor | None = None,
) -> EntryLensDecision:
    if not decision.engaged:
        return decision
    scores = packet.get("scores") if packet is not None else None
    record: dict[str, Any] = {
        "event": "kis_entry_gate",
        "symbol": symbol,
        "reason": decision.reason,
        "verdict": decision.verdict,
        "kill_switch": decision.kill_switch,
        "allowed": decision.allowed,
        "proposed_quantity": quantity,
        "proposed_notional": notional,
        "gated_quantity": decision.quantity,
        "gated_notional": decision.notional,
        "packet_schema": SCHEMA if packet is not None else None,
        "scores": scores if isinstance(scores, dict) else None,
        "halted": bool(monitor.halted) if monitor is not None else False,
    }
    try:
        TradeJournal(journal_path).write(record)
    except (OSError, ValueError):
        if decision.reason == "lens_journal_unavailable":
            return decision
        return _block("lens_journal_unavailable", verdict=decision.verdict, kill_switch=decision.kill_switch)
    return decision


def _observe_facts(
    monitor: KillSwitchMonitor,
    facts: EntryLensFacts,
    stamp: str | None,
) -> None:
    if facts.equity_day and facts.equity is not None and _finite(facts.equity):
        monitor.observe_equity(facts.equity_day, facts.equity, stamp)
    if facts.closed_trade_pnl is not None and _finite(facts.closed_trade_pnl):
        monitor.observe_closed_trade(facts.closed_trade_pnl, stamp)
    if facts.slippage_pct is not None and _finite(facts.slippage_pct):
        monitor.observe_slippage(facts.slippage_pct, stamp)


def _closed_bars(bars: Sequence[Bar], as_of: datetime | None) -> list[Bar]:
    cutoff = _aware(as_of) if as_of is not None else None
    closed: list[Bar] = []
    for bar in bars:
        if cutoff is not None and parse_bar_time(bar.timestamp) > cutoff:
            continue
        closed.append(bar)
    return closed


def _lens_timeframe(preferred: str, fallback: str) -> str:
    raw = (preferred or fallback or "D").strip()
    key = raw.upper().replace(" ", "")
    mapped = _TIMEFRAME_ALIASES.get(key, raw)
    timeframe_seconds(mapped)
    return mapped


def _whole_shares(value: float | Decimal) -> int:
    if isinstance(value, float) and not isfinite(value):
        return 0
    try:
        decimal = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError):
        return 0
    if not decimal.is_finite() or decimal <= 0:
        return 0
    return int(decimal.to_integral_value(rounding=ROUND_FLOOR))


def _reduced_notional(notional: float, multiplier: float) -> float | None:
    if not _finite(notional) or notional <= 0:
        return None
    reduced = (Decimal(str(notional)) * Decimal(str(multiplier))).quantize(
        Decimal("0.01"),
        rounding=ROUND_FLOOR,
    )
    if reduced <= 0 or reduced >= Decimal(str(notional)):
        return None
    return float(reduced)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return _aware(value).isoformat()


def _finite(value: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
