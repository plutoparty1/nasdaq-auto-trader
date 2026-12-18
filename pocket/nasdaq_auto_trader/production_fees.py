"""Account-linked fee evidence; planning assumptions never establish approval."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from .ai_quant_lab.types import JsonValue
from .fee_estimate_evidence import (
    BROKER_ESTIMATE_KIND,
    FEE_ESTIMATE_EVIDENCE_NAME,
    MAX_EVIDENCE_BYTES,
    validated_broker_fee_estimate,
)
from .live_authorization import broker_authorization_digest
from .production_runtime import ProductionRuntime


@dataclass(frozen=True, slots=True)
class FeeScheduleInput:
    commission_rate: float
    minimum_fee_usd: float
    tax_rate: float
    source: str
    source_kind: str = "manual_account_document"
    effective_from: str = ""
    effective_to: str = ""


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    commission_rate: float
    minimum_fee_usd: float
    tax_rate: float
    source: str
    reviewed_at: str
    account_digest: str
    source_kind: str = "manual_account_document"
    effective_from: str = ""
    effective_to: str = ""
    verification_method: str = "manual_user_verified"
    evidence_trade_count: int | None = None
    evidence_checked_at: str = ""
    sell_charge_floor_usd: float | None = None
    prepared_at: str = ""


def parse_fee_schedule(payload: str, account_digest: str, *, evidence: dict | None = None,
                       now: datetime | None = None, allow_expired: bool = False) -> FeeSchedule | None:
    try:
        value: JsonValue = json.loads(payload)
        if not isinstance(value, dict):
            return None
        now = now or datetime.now(UTC)
        if value.get("source_kind") == BROKER_ESTIMATE_KIND:
            if not isinstance(evidence, dict):
                return None
            terms = validated_broker_fee_estimate(value, evidence, account_digest, now, allow_expired=allow_expired)
            return FeeSchedule(
                terms["commission_rate"], terms["minimum_fee_usd"], terms["tax_rate"],
                terms["source"], "", account_digest, BROKER_ESTIMATE_KIND,
                terms["effective_from"], terms["effective_to"], terms["verification_method"],
                terms["evidence_trade_count"], terms["evidence_checked_at"],
                terms["sell_charge_floor_usd"], terms["prepared_at"],
            )
        estimated = (value.get("source_kind") == "user_accepted_estimate"
                     and value.get("verification_method") == "user_accepted_estimate"
                     and value.get("estimate_accepted") is True and value.get("confirmed") is False)
        actual = (value.get("source_kind") == "manual_account_document"
                  and value.get("verification_method") == "manual_user_verified"
                  and value.get("confirmed") is True)
        if not (estimated or actual):
            return None
        if value.get("account_digest") != account_digest:
            return None
        commission, minimum, tax = (value.get("commission_rate"), value.get("minimum_fee_usd"), value.get("tax_rate"))
        if not isinstance(commission, int | float) or isinstance(commission, bool):
            return None
        if not isinstance(minimum, int | float) or isinstance(minimum, bool):
            return None
        if not isinstance(tax, int | float) or isinstance(tax, bool):
            return None
        if any(not math.isfinite(rate) or rate < 0 for rate in (commission, minimum, tax)):
            return None
        if commission >= 1 or tax >= 1:
            return None
        source, reviewed_at = value.get("source"), value.get("reviewed_at")
        if not isinstance(source, str) or not source.strip() or not isinstance(reviewed_at, str):
            return None
        reviewed = datetime.fromisoformat(reviewed_at)
        if reviewed.tzinfo is None:
            return None
        if value.get("currency") != "USD" or not source.strip():
            return None
        today = now.astimezone(ZoneInfo("America/New_York")).date()
        effective_from = date.fromisoformat(value["effective_from"])
        effective_to = date.fromisoformat(value["effective_to"])
        if today < effective_from or (not allow_expired and today > effective_to) or reviewed > now:
            return None
        if estimated and (effective_to - effective_from).days > 30:
            return None
        return FeeSchedule(float(commission), float(minimum), float(tax), source.strip(),
                           reviewed_at, account_digest, str(value["source_kind"]),
                           effective_from.isoformat(), effective_to.isoformat(), str(value["verification_method"]))
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        return None


def load_fee_schedule(runtime: ProductionRuntime, *, now: datetime | None = None,
                      allow_expired: bool = True) -> FeeSchedule | None:
    try:
        payload = (runtime.app_dir / "fee-review.json").read_text(encoding="utf-8-sig")
        value = json.loads(payload)
        evidence = None
        if isinstance(value, dict) and value.get("source_kind") == BROKER_ESTIMATE_KIND:
            # The evidence path is fixed. Never trust paths inside a draft.
            with (runtime.app_dir / FEE_ESTIMATE_EVIDENCE_NAME).open("rb") as stream:
                raw = stream.read(MAX_EVIDENCE_BYTES + 1)
            if len(raw) > MAX_EVIDENCE_BYTES:
                return None
            evidence = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    return parse_fee_schedule(payload, broker_authorization_digest(runtime.config), evidence=evidence, now=now,
                              allow_expired=allow_expired)
