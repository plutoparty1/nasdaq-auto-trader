"""Resolve stale uncertain buy claims only when broker evidence rules out a fill.

A buy submission that ends in an unclassified broker error leaves its durable
claim in SUBMITTING; the next engine start turns it into UNCERTAIN
(recover_interrupted_claims). Any UNCERTAIN buy claim then blocks every later
automatic order with automatic_order_reconciliation_required. Nothing in the
engine ever cleared that state, so one unclassified error stopped all automatic
orders indefinitely.

This module clears such a claim only when all of the following hold:
- the claim is an UNCERTAIN buy claim (no sell receipt, no buy receipt);
- its market date is strictly before the current US Eastern date, so the
  DAY order can no longer be working;
- the broker reports no open orders at all;
- broker order history for [claim date, today] is readable and contains no buy
  order for any symbol (filled, open or otherwise).
Anything unknown (history unavailable, open order, any buy in history) keeps
the claim UNCERTAIN, so the existing fail-closed block stays in place.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from .automatic_buy_receipts import OrderHistorySource
from .market_hours import EASTERN
from .session_claims import ClaimStatus

if TYPE_CHECKING:
    from .engine import TradingEngine


@runtime_checkable
class OpenOrderSource(Protocol):
    def list_open_orders(self) -> Sequence[Any]: ...


def _eastern_date(now: datetime) -> str:
    return now.astimezone(EASTERN).date().isoformat()


def uncertain_buy_claims(engine: "TradingEngine") -> list[tuple[str, str]]:
    store = engine.automatic_order_guard.session_store
    found: list[tuple[str, str]] = []
    for digest, record in store.list_claims():
        if (
            record.status is ClaimStatus.UNCERTAIN
            and record.sell_receipt is None
            and record.buy_receipt is None
        ):
            found.append((digest, record.market_date))
    return sorted(found, key=lambda item: item[1])


def reconcile_stale_uncertain_buy_claims(
    engine: "TradingEngine",
    now: datetime | None = None,
    trigger: str = "order_attempt",
) -> dict[str, Any]:
    """Return a summary; never raises. Resolves only with clear broker evidence."""
    now = now or engine._clock()
    today = _eastern_date(now)
    summary: dict[str, Any] = {
        "checked_at": now.isoformat(), "resolved": [], "pending": [], "reason": "",
        "trigger": trigger,
    }
    try:
        claims = uncertain_buy_claims(engine)
    except Exception:  # noqa: BLE001 - diagnostics only
        summary["reason"] = "claim_store_unavailable"
        _audit(engine, summary)
        return summary
    if not claims:
        summary["reason"] = "no_uncertain_buy_claim"
        return summary
    summary["pending"] = [{"market_date": day} for _, day in claims]
    stale = [(digest, day) for digest, day in claims if day and day < today]
    if not stale:
        summary["reason"] = "uncertain_claim_from_current_session"
        _audit(engine, summary)
        return summary
    broker = engine.broker
    if not isinstance(broker, OrderHistorySource) or not isinstance(broker, OpenOrderSource):
        summary["reason"] = "broker_history_unavailable"
        _audit(engine, summary)
        return summary
    try:
        if list(broker.list_open_orders()):
            summary["reason"] = "broker_open_orders_present"
            _audit(engine, summary)
            return summary
        start = min(day for _, day in stale).replace("-", "")
        history = list(broker.list_order_history(start, today.replace("-", "")))
    except Exception:  # noqa: BLE001 - unknown broker state keeps the block
        summary["reason"] = "broker_history_unavailable"
        _audit(engine, summary)
        return summary
    buys = [item for item in history if str(getattr(item, "side", "")).lower() == "buy"]
    if buys:
        summary["reason"] = "broker_buy_order_in_history"
        summary["buy_orders_in_history"] = len(buys)
        _audit(engine, summary)
        return summary
    store = engine.automatic_order_guard.session_store
    resolved_digests: set[str] = set()
    for digest, day in stale:
        try:
            if store.resolve_uncertain_buy_claim(digest):
                summary["resolved"].append({"market_date": day, "digest_prefix": digest[:12]})
                resolved_digests.add(digest)
        except Exception:  # noqa: BLE001
            summary["reason"] = "claim_store_write_failed"
            _audit(engine, summary)
            return summary
    summary["pending"] = [{"market_date": day} for digest, day in claims if digest not in resolved_digests]
    summary["reason"] = "resolved_no_broker_buy_evidence" if summary["resolved"] else "nothing_resolved"
    _audit(engine, summary)
    return summary


def _audit(engine: "TradingEngine", summary: dict[str, Any]) -> None:
    append = getattr(getattr(engine.automatic_order_guard, "audit", None), "append", None)
    if not callable(append):
        return
    try:
        from .ai_quant_lab.audit_logger import AuditEvent
        append(AuditEvent("uncertain_buy_claim_reconciled", payload={
            "reason": summary.get("reason", ""),
            "trigger": summary.get("trigger", ""),
            "resolved": list(summary.get("resolved", [])),
            "pending": list(summary.get("pending", [])),
        }))
    except Exception:  # noqa: BLE001 - audit failure must not change trading state
        return
