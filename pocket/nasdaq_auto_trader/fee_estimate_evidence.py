"""Construct a review-only estimate from account-linked settled executions."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_CEILING
import json

from .market_hours import EASTERN
from .settled_fee_observations import FeeObservationError, parse_fee_observations

BROKER_ESTIMATE_KIND = "broker_observed_estimate"
BROKER_ESTIMATE_METHOD = "settled_execution_envelope"
FEE_ESTIMATE_EVIDENCE_NAME = "fee-estimate-evidence.json"
MAX_EVIDENCE_BYTES = 1024 * 1024
COMMISSION_FLOOR = Decimal("0.003")
COMMISSION_STEP = Decimal("0.0001")
MINIMUM_FEE_USD = Decimal("0.02")
SELL_TAX_RATE_FLOOR = Decimal("0.0001")
SELL_CHARGE_FLOOR_USD = Decimal("0.01")


def build_broker_fee_estimate(payload: dict, account_digest: str, now: datetime) -> dict:
    """Return a deterministic unsigned proposal; never create a user's approval."""
    if now.tzinfo is None or now.utcoffset() is None or not account_digest:
        raise FeeObservationError("fee_estimate_scope_invalid")
    observed = parse_fee_observations(payload, account_digest, now)
    if not observed.fresh(now):
        raise FeeObservationError("fee_estimate_observation_stale")
    purchases = [trade for trade in observed.trades if trade["side"] == "buy"]
    if not purchases or not observed.sale_reconciliation:
        raise FeeObservationError("fee_estimate_buy_and_sell_evidence_required")
    # Keep the existing 1-cent rounding allowance. If any buy reported
    # additional foreign costs, include them in the rate envelope, too.
    buy_upper = max(
        (Decimal(trade["charges"]) + Decimal("0.01"))
        / (Decimal(trade["quantity"]) * Decimal(trade["price"]))
        for trade in purchases
    )
    commission = max(COMMISSION_FLOOR, observed.domestic_rate_upper, buy_upper).quantize(
        COMMISSION_STEP, rounding=ROUND_CEILING,
    )
    if commission >= 1:
        raise FeeObservationError("fee_estimate_invalid_commission")
    foreign = max(SELL_CHARGE_FLOOR_USD, observed.foreign_sell_floor)
    start = now.astimezone(EASTERN).date()
    return {
        "schema_version": 1,
        "account_digest": account_digest,
        "currency": "USD",
        "source_kind": BROKER_ESTIMATE_KIND,
        "verification_method": BROKER_ESTIMATE_METHOD,
        "confirmed": False,
        "estimate_accepted": False,
        "source": "KIS NASD/USD settled execution planning estimate; evidence SHA-256 "
                  + observed.evidence_digest,
        "prepared_at": now.astimezone(UTC).isoformat(),
        "effective_from": start.isoformat(),
        "effective_to": (start + timedelta(days=30)).isoformat(),
        "commission_rate": float(commission),
        "minimum_fee_usd": float(MINIMUM_FEE_USD),
        "tax_rate": float(SELL_TAX_RATE_FLOOR),
        "sell_charge_floor_usd": float(foreign),
        "evidence_checked_at": observed.checked_at.isoformat(),
        "evidence_trade_count": len(observed.trades),
        "evidence_digest": observed.evidence_digest,
    }


def validated_broker_fee_estimate(value: dict, evidence: dict,
                                  account_digest: str, now: datetime, *,
                                  allow_expired: bool = False) -> dict:
    """Rebuild and validate terms at their dated preparation time.

    This file is the signed-review input, not the rolling actual-fee cache.
    It needs fresh data at preparation; the order engine separately requires
    fresh rolling evidence before a new purchase.
    """
    prepared = datetime.fromisoformat(value["prepared_at"])
    if prepared.tzinfo is None or now.tzinfo is None or prepared > now:
        raise FeeObservationError("fee_estimate_prepared_at_invalid")
    expected = build_broker_fee_estimate(evidence, account_digest, prepared)
    # Canonical JSON rejects flag/type substitutions (False == 0 in Python).
    if json.dumps(value, sort_keys=True, allow_nan=False) != json.dumps(expected, sort_keys=True, allow_nan=False):
        raise FeeObservationError("fee_estimate_terms_mismatch")
    today = now.astimezone(EASTERN).date().isoformat()
    if today < expected["effective_from"] or (not allow_expired and today > expected["effective_to"]):
        raise FeeObservationError("fee_estimate_period_invalid")
    return expected
