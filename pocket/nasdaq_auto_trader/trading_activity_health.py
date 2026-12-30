"""Explain why automatic trading is idle and alert on silent inactivity.

Read-only. Reads the durable session claims and the tail of the audit log and
returns a small summary for the overview:
- unresolved uncertain buy claims (these block every automatic order with
  automatic_order_reconciliation_required);
- last decision / order intent / submitted order / blocked order timestamps;
- the latest block reason, with a Korean explanation;
- an inactivity alert when automatic operation is enabled but no decision was
  recorded during the latest completed regular sessions.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .buy_candidate_reason import load_session_buy_candidates
from .market_hours import EASTERN
from .order_block_reasons import REASON_KO as BLOCK_REASON_KO
from .order_block_reasons import korean_block_reason
from .safety_halt_guard import SafetyHaltGuard, consent_expiry_alerts, safety_halt_guard_path

INACTIVITY_SESSIONS = 2
_BLOCK_RANK = {"market_close_stop_active": 0, "live_authorization_attempt_limit_reached": 0,
               "automatic_order_reconciliation_required": 3}

REASON_KO = BLOCK_REASON_KO


def _read_claims(session_path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return []
    claims = payload.get("claims") if isinstance(payload, dict) else None
    if not isinstance(claims, dict):
        return []
    out = []
    for digest, value in claims.items():
        if isinstance(value, dict):
            out.append({"digest_prefix": str(digest)[:12], **value})
    return out


_KINDS = (
    b'"operational_decision"', b'"automatic_order_intent"',
    b'"automatic_order_submitted"', b'"automatic_order_blocked"',
)


def _tail_events(audit_path: Path) -> list[dict[str, Any]]:
    events = []
    try:
        with audit_path.open("rb") as handle:
            for line in handle:
                if not any(kind in line for kind in _KINDS):
                    continue
                try:
                    item = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(item, dict):
                    events.append(item)
    except OSError:
        return []
    return events


def _session_dates_before(now: datetime, count: int) -> list[str]:
    """Latest completed NASDAQ regular sessions before now (holidays excluded)."""
    eastern = now.astimezone(EASTERN)
    try:
        from .market_hours import NASDAQ
        start = (eastern.date() - timedelta(days=15)).isoformat()
        schedule = NASDAQ.schedule(start_date=start, end_date=eastern.date().isoformat())
        done = [
            idx.date().isoformat()
            for idx, row in schedule.iterrows()
            if row["market_close"].to_pydatetime() <= now
        ]
        if done:
            return list(reversed(done[-count:]))
    except Exception:  # noqa: BLE001 - fall back to weekdays
        pass
    day = eastern.date()
    if eastern.hour < 16:
        day -= timedelta(days=1)
    dates: list[str] = []
    while len(dates) < count:
        if day.weekday() < 5:
            dates.append(day.isoformat())
        day -= timedelta(days=1)
    return dates


def _eastern_day(timestamp: str) -> str:
    try:
        return datetime.fromisoformat(timestamp).astimezone(EASTERN).date().isoformat()
    except ValueError:
        return ""


def trading_activity_summary(
    session_path: Path | None,
    audit_path: Path | None,
    *,
    automatic_enabled: bool,
    now: datetime | None = None,
    safety_halt_path: Path | None = None,
    consent_expires_at: str | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    claims = _read_claims(session_path) if session_path else []
    uncertain = [
        {"market_date": str(c.get("market_date") or ""), "digest_prefix": c["digest_prefix"]}
        for c in claims
        if c.get("status") == "uncertain" and not c.get("sell_receipt")
    ]
    submitting = [c for c in claims if c.get("status") == "submitting"]
    events = _tail_events(audit_path) if audit_path else []
    last: dict[str, str] = {}
    decision_days: set[str] = set()
    last_block: dict[str, Any] = {}
    block_counts: dict[str, int] = {}
    for event in events:
        kind = str(event.get("event_type") or "")
        ts = str(event.get("timestamp") or "")
        if not ts:
            continue
        if kind in {"operational_decision", "automatic_order_intent", "automatic_order_submitted", "automatic_order_blocked"}:
            last[kind] = max(last.get(kind, ""), ts)
        if kind == "operational_decision":
            decision_days.add(_eastern_day(ts))
        if kind == "automatic_order_blocked":
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            reason = str(payload.get("reason") or "")
            day_now = _eastern_day(ts)
            if last_block and _eastern_day(last_block.get("at", "")) != day_now:
                last_block = {}
            # Within one session keep the root cause: a reconciliation block
            # outranks the attempt-limit and close-stop blocks that follow it.
            rank = _BLOCK_RANK.get(reason, 1)
            if not last_block or rank >= _BLOCK_RANK.get(last_block.get("reason", ""), 1):
                last_block = {"at": ts, "reason": reason, "symbol": str(payload.get("symbol") or ""),
                              "side": str(payload.get("side") or "")}
            day = _eastern_day(ts)
            block_counts[day] = block_counts.get(day, 0) + 1

    alerts: list[dict[str, str]] = []
    why: list[str] = []
    candidates = load_session_buy_candidates(session_path)
    zero_candidates = (
        isinstance(candidates, dict)
        and int(candidates.get("candidate_count") or 0) == 0
        and str(candidates.get("code") or "") == "zero_buy_candidates"
    )
    # Surface the empty-candidate cause even when an uncertain record is also
    # present. The uncertain warning used to hide every other idle reason.
    if zero_candidates:
        message = str(candidates.get("message_ko") or "매수 후보 0개")
        why.append(message)
        alerts.append({"code": "zero_buy_candidates", "level": "warning", "message": message})
    if uncertain:
        dates = ", ".join(sorted({c["market_date"] for c in uncertain if c["market_date"]}))
        why.append(f"확정되지 않은 이전 주문 기록 {len(uncertain)}건({dates})이 남아 자동 주문이 보류됩니다.")
        alerts.append({"code": "uncertain_claim_pending", "level": "warning",
                       "message": f"이전 주문 결과 미확정 기록 {len(uncertain)}건({dates}) 때문에 자동 주문이 막혀 있습니다. 증권사 주문·체결 내역 대조가 필요합니다."})
    if submitting:
        why.append(f"제출 중으로 남은 주문 기록 {len(submitting)}건이 있습니다.")
    if last_block:
        reason = last_block.get("reason", "")
        why.append("최근 주문 보류 사유: " + korean_block_reason(reason))

    sessions = _session_dates_before(now, INACTIVITY_SESSIONS)
    missing = [d for d in sessions if d not in decision_days]
    if automatic_enabled and events and len(missing) == len(sessions):
        alerts.append({"code": "no_decision_recent_sessions", "level": "warning",
                       "message": f"최근 {INACTIVITY_SESSIONS}개 정규장({', '.join(sessions)}) 동안 판단 기록이 없습니다. 엔진 동작과 자동운용 상태를 확인해 주세요."})
    submitted = last.get("automatic_order_submitted", "")
    blocked_sessions = [d for d in sessions if block_counts.get(d)]
    if automatic_enabled and blocked_sessions and (not submitted or _eastern_day(submitted) < min(blocked_sessions)):
        alerts.append({"code": "orders_blocked_recent_sessions", "level": "warning",
                       "message": f"정규장({', '.join(blocked_sessions)})에서 주문 신호가 있었지만 모두 보류되어 접수된 주문이 없습니다."})
    halt_path = safety_halt_path if safety_halt_path is not None else safety_halt_guard_path(session_path)
    halt_info = SafetyHaltGuard(halt_path).summary(now) if (halt_path is not None and halt_path.exists()) else {"halted": False, "reasons": []}
    if halt_info.get("halted"):
        reasons_txt = ", ".join(halt_info.get("reasons") or [])
        why.append(f"자동 안전 중단 가드 작동 중({reasons_txt}) — 신규 매수만 보류, 보호 매도는 유지됩니다.")
        alerts.append({
            "code": "safety_halt_active",
            "level": "warning",
            "message": f"자동 안전 중단 가드가 작동해 신규 매수를 보류 중입니다({reasons_txt}). 보유 종목 보호 손절은 유지됩니다.",
        })
    for c_alert in consent_expiry_alerts(consent_expires_at, now):
        alerts.append(c_alert)
        why.append(c_alert["message"])
    return {
        "checked_at": now.isoformat(),
        "safety_halt": halt_info,
        "uncertain_buy_claims": uncertain,
        "submitting_claims": len(submitting),
        "last_decision_at": last.get("operational_decision", ""),
        "last_order_intent_at": last.get("automatic_order_intent", ""),
        "last_order_submitted_at": submitted,
        "last_order_blocked": last_block,
        "why_not_trading": why,
        "alerts": alerts,
        "recent_sessions_checked": sessions,
        "buy_candidates": candidates if isinstance(candidates, dict) else {},
    }
