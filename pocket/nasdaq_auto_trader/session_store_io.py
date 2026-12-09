from __future__ import annotations

import json
import os
from dataclasses import asdict
from math import isfinite
from pathlib import Path

from .ai_quant_lab.types import JsonValue
from .session_claims import AcceptedBuyReceipt, AcceptedSellReceipt, ClaimRecord, ClaimStatus
from .session_safety_reservation import PersistedSafetyState
from .session_state_codec import parse_claims, parse_safety_state, required_market_date


class SessionPayloadError(RuntimeError):
    pass


def read_session_payload(
    path: Path,
) -> tuple[PersistedSafetyState, dict[str, ClaimRecord]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") not in (1, 2):
        raise SessionPayloadError("session_store_corrupt")
    raw_safety = payload.get("safety")
    raw_claims = payload.get("claims")
    if not isinstance(raw_safety, dict) or not isinstance(raw_claims, dict):
        raise SessionPayloadError("session_store_corrupt")
    parsed = parse_safety_state(raw_safety)
    safety = PersistedSafetyState(
        market_date=parsed.market_date,
        buy_count=parsed.buy_count,
        sell_count=parsed.sell_count,
        last_order_at=parsed.last_order_at,
        daily_loss_breached=parsed.daily_loss_breached,
        baseline_observed=parsed.baseline_observed,
        position_high_water=parsed.position_high_water,
        closed_position_symbols=parsed.closed_position_symbols,
        position_state_versions=parsed.position_state_versions,
    )
    claims = {
        digest: ClaimRecord(
            ClaimStatus(status),
            market_date or safety.market_date,
            _buy_receipt(raw_claims[digest]),
            _sell_receipt(raw_claims[digest], status, market_date),
        )
        for digest, (status, market_date) in parse_claims(raw_claims).items()
    }
    return safety, claims


def write_session_payload(
    path: Path,
    safety: PersistedSafetyState,
    claims: dict[str, ClaimRecord],
) -> None:
    payload = {
        # An older binary must stop if it cannot honor an outstanding sell.
        "schema_version": 2 if any(record.sell_receipt for record in claims.values()) else 1,
        "safety": asdict(safety),
        "claims": {
            digest: {
                "status": record.status.value,
                "market_date": record.market_date,
                "buy_receipt": asdict(record.buy_receipt) if record.buy_receipt else None,
                **({"sell_receipt": asdict(record.sell_receipt)} if record.sell_receipt else {}),
            }
            for digest, record in claims.items()
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(payload, output, ensure_ascii=False, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def _buy_receipt(raw: JsonValue) -> AcceptedBuyReceipt | None:
    value = raw.get("buy_receipt") if isinstance(raw, dict) else None
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SessionPayloadError("buy_receipt_invalid")
    order_id, symbol, market_date = (value.get(key) for key in ("order_id", "symbol", "market_date"))
    initial_qty = value.get("initial_position_qty")
    planned_qty = value.get("planned_quantity", 1.0)
    if (
        not isinstance(order_id, str) or not isinstance(symbol, str) or not symbol
        or not isinstance(market_date, str)
        or not isinstance(initial_qty, (int, float)) or isinstance(initial_qty, bool)
        or not isfinite(initial_qty) or initial_qty < 0
        or not isinstance(planned_qty, int | float) or isinstance(planned_qty, bool)
        or not isfinite(planned_qty) or planned_qty <= 0
    ):
        raise SessionPayloadError("buy_receipt_invalid")
    _ = required_market_date(market_date)
    return AcceptedBuyReceipt(order_id, symbol, market_date, initial_qty, float(planned_qty))


def _sell_receipt(raw: JsonValue, status: str, claim_date: str) -> AcceptedSellReceipt | None:
    value = raw.get("sell_receipt") if isinstance(raw, dict) else None
    if value is None:
        return None
    if not isinstance(value, dict) or status == ClaimStatus.REJECTED or raw.get("buy_receipt") is not None:
        raise SessionPayloadError("sell_receipt_invalid")
    order, symbol, day, account = (value.get(k) for k in ("order_id", "symbol", "market_date", "account_digest"))
    initial, qty = value.get("initial_position_qty"), value.get("planned_quantity")
    if not (isinstance(order, str) and order.strip() == order and (order or status != ClaimStatus.SUBMITTED)
            and all(isinstance(v, str) and v.strip() == v and v for v in (symbol, day, account))
            and day == claim_date and type(initial) in (int, float) and type(qty) in (int, float)
            and isfinite(initial) and isfinite(qty) and 0 < qty <= initial):
        raise SessionPayloadError("sell_receipt_invalid")
    return AcceptedSellReceipt(order, symbol, day, float(initial), float(qty), account)
