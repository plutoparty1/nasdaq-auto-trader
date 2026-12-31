"""Classify broker failures that may keep live monitoring of existing holdings."""
from __future__ import annotations

from re import fullmatch

from .brokers.common import BrokerOrderRejected, BrokerRequestError
from .brokers.kis_diagnostics import ORDER_PATH, public_diagnostics

_AUTH_OR_SYSTEM = (
    "EGW00103", "EGW00105", "EGW00121", "EGW00123", "EGW00206", "EGW00304",
)


def broker_diagnostics(exc: BaseException) -> dict:
    return public_diagnostics(getattr(exc, "diagnostics", {}))


def is_auth_or_integrity_failure(exc: BaseException) -> bool:
    diagnostics = broker_diagnostics(exc)
    code = str(diagnostics.get("msg_cd") or getattr(exc, "code", "") or "")
    text = str(exc)
    if code.startswith("EGW") or any(item in text for item in _AUTH_OR_SYSTEM):
        return True
    status = diagnostics.get("http_status")
    return status in {401, 403}


def is_recoverable_entry_rejection(exc: BaseException) -> bool:
    """True only for a completed broker business rejection of a new entry.

    Timeouts, lost responses, gateway/auth errors and payloads that may still
    hide an accepted order stay fatal/uncertain and must halt live trading.
    """
    if is_auth_or_integrity_failure(exc):
        return False
    if isinstance(exc, BrokerOrderRejected):
        diagnostics = broker_diagnostics(exc)
        side = str(diagnostics.get("side") or "buy")
        return side != "sell"
    if not isinstance(exc, BrokerRequestError):
        return False
    diagnostics = broker_diagnostics(exc)
    code = str(diagnostics.get("msg_cd") or "")
    return bool(
        diagnostics.get("endpoint") == ORDER_PATH
        and diagnostics.get("method") == "POST"
        and diagnostics.get("http_status") == 200
        and str(diagnostics.get("rt_cd") or "") not in ("", "0")
        and fullmatch(r"APBK[0-9]{4}", code)
        and str(diagnostics.get("side") or "buy") != "sell"
        and not diagnostics.get("order_id_present")
    )
