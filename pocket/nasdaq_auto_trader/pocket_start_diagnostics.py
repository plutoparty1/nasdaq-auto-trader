"""Bounded evidence of why an already-armed recurring session did not start."""
from __future__ import annotations

from datetime import UTC, date, datetime
import json
import os
from pathlib import Path

from .file_lock import FileLockTimeout, exclusive_file_lock
from .market_hours import EASTERN

MAX_SESSIONS = 30
MAX_BYTES = 128 * 1024
UNKNOWN_REASON = "unclassified_start_blocker"

# Never persist raw broker messages, consent IDs, or other free text. An unknown
# code still leaves durable evidence of a blocked attempt, with no secret data.
REASON_CODES = frozenset({
    UNKNOWN_REASON, "account_baseline_required", "account_funding_required",
    "actual_fee_review_required", "approval_issuance_failed", "broker_live_lease_active",
    "broker_live_lease_unavailable", "budget_cannot_afford_minimum_share",
    "existing_open_orders_require_reconciliation", "existing_positions_require_separate_management_review",
    "kis_readonly_account_unavailable", "live_authorization_required", "managed_receipts_lock_timeout",
    "other_trader_process_present", "outside_regular_session", "pocket_account_unavailable",
    "pocket_loss_or_period_limit", "pocket_period_expired", "preflight_required",
    "preflight_review_changed", "preflight_review_required", "production_account_review_missing",
    "production_approval_expired", "production_approval_required", "production_start_failed",
    "production_start_state_changed", "recurring_binding_changed", "recurring_consent_not_yet_valid",
    "session_store_corrupt", "session_store_lock_timeout", "start_blocked",
    "stop_operation_before_approval", "stop_operation_before_mode_change", "strategy_live_not_approved",
    "universe_checksum_mismatch", "universe_refresh_required", "universe_snapshot_stale",
    "valid_account_fee_schedule_required",
})


def _read_sessions(path: Path) -> dict[str, dict[str, str]]:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > MAX_BYTES:
        raise ValueError("recurring_blocker_audit_oversized")
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("sessions"), dict):
        raise ValueError("recurring_blocker_audit_invalid")
    sessions = value["sessions"]
    if len(sessions) > MAX_SESSIONS:
        raise ValueError("recurring_blocker_audit_invalid")
    for day, reasons in sessions.items():
        if date.fromisoformat(day).isoformat() != day or not isinstance(reasons, dict) or not reasons:
            raise ValueError("recurring_blocker_audit_invalid")
        for code, at in reasons.items():
            if code not in REASON_CODES or not isinstance(at, str):
                raise ValueError("recurring_blocker_audit_invalid")
            first = datetime.fromisoformat(at)
            if first.utcoffset() is None or first.astimezone(EASTERN).date().isoformat() != day:
                raise ValueError("recurring_blocker_audit_invalid")
    return sessions


def record_start_blockers(consent_path: Path, now: datetime, reasons: list[str] | tuple[str, ...]) -> bool:
    """Record each coded blocker once per US market date. Never alters consent.

    A false return means no new record was written (duplicate, or unavailable
    diagnostics). The caller must not use this result to make a trading decision.
    """
    if not reasons or now.utcoffset() is None:
        return False
    day = now.astimezone(EASTERN).date().isoformat()
    timestamp = now.astimezone(UTC).isoformat()
    codes = {reason if isinstance(reason, str) and reason in REASON_CODES else UNKNOWN_REASON
             for reason in reasons}
    path = consent_path.with_name("recurring-blockers.json")
    temporary = path.with_suffix(".tmp")
    try:
        with exclusive_file_lock(path.with_suffix(".lock"), 0.1):
            sessions = _read_sessions(path)
            added = codes.difference(sessions.get(day, {}))
            if not added:
                return False
            blocked = sessions.setdefault(day, {})
            blocked.update((code, timestamp) for code in added)
            sessions = {key: sessions[key] for key in sorted(sessions)[-MAX_SESSIONS:]}
            if day not in sessions:
                return False
            try:
                with temporary.open("w", encoding="utf-8") as handle:
                    json.dump({"schema_version": 1, "sessions": sessions}, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return True
    except (FileLockTimeout, OSError, ValueError, OverflowError, RecursionError):
        return False
