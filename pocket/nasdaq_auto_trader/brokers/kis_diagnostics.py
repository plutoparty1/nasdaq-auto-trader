"""Sanitized KIS rejection diagnostics. Never include credentials or account numbers."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request

from ..redaction import redact_text

JsonObject = dict[str, Any]

ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
_SAFE_KEYS = (
    "rt_cd", "msg_cd", "msg1", "http_status", "endpoint", "method",
    "symbol", "exchange", "side", "order_id_present",
)
_SECRET_KEYS = frozenset({
    "cano", "acnt_prdt_cd", "authorization", "appkey", "appsecret",
    "access_token", "token", "account_no", "account_number",
})
_BUY_TR_IDS = frozenset({"TTTT1002U", "VTTT1002U"})
_SELL_TR_IDS = frozenset({"TTTT1006U", "VTTT1006U", "VTTT1001U"})


def sanitize_kis_text(value: object, secrets: tuple[str, ...] = ()) -> str:
    text = "" if value is None else str(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return redact_text(text)[:500]


def credential_secrets(credentials: object, access_token: str | None = None) -> tuple[str, ...]:
    values = [
        getattr(credentials, "app_key", ""),
        getattr(credentials, "app_secret", ""),
        getattr(credentials, "account_no", ""),
        access_token or "",
    ]
    return tuple(str(value) for value in values if value)


def parse_kis_error_payload(raw: str) -> JsonObject:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _safe_field(value: object, secrets: tuple[str, ...]) -> str:
    if value in (None, ""):
        return ""
    return sanitize_kis_text(value, secrets)


def _order_side(body: JsonObject, tr_id: str) -> str:
    if tr_id in _SELL_TR_IDS or str(body.get("SLL_TYPE") or "") == "00":
        return "sell"
    if tr_id in _BUY_TR_IDS or body.get("PDNO"):
        return "buy" if tr_id in _BUY_TR_IDS or str(body.get("SLL_TYPE") or "") == "" else ""
    return ""


def kis_error_diagnostics(
    payload: JsonObject | None,
    request: Request | None = None,
    *,
    http_status: int | None = None,
    secrets: tuple[str, ...] = (),
) -> JsonObject:
    data = payload if isinstance(payload, dict) else {}
    diagnostics: JsonObject = {}
    for key in ("rt_cd", "msg_cd", "msg1"):
        value = _safe_field(data.get(key), secrets)
        if value:
            diagnostics[key] = value
    if http_status is not None:
        diagnostics["http_status"] = int(http_status)
    if request is not None:
        diagnostics["method"] = request.get_method()
        diagnostics["endpoint"] = urlsplit(request.full_url).path
        body = _request_body(request)
        tr_id = str(request.headers.get("tr_id") or request.headers.get("Tr_id") or "")
        symbol = _safe_field(body.get("PDNO") or body.get("pdno"), secrets)
        exchange = _safe_field(body.get("OVRS_EXCG_CD") or body.get("ovrs_excg_cd"), secrets)
        side = _order_side(body, tr_id)
        if symbol:
            diagnostics["symbol"] = symbol
        if exchange:
            diagnostics["exchange"] = exchange
        if side:
            diagnostics["side"] = side
    if order_ids_present(data):
        diagnostics["order_id_present"] = True
    return {key: diagnostics[key] for key in _SAFE_KEYS if key in diagnostics}


def public_diagnostics(value: object) -> JsonObject:
    if not isinstance(value, dict):
        return {}
    cleaned: JsonObject = {}
    for key, item in value.items():
        normalized = str(key).lower().replace("-", "_")
        if normalized in _SECRET_KEYS or key not in _SAFE_KEYS:
            continue
        if key == "http_status":
            try:
                cleaned[key] = int(item)
            except (TypeError, ValueError):
                continue
        elif key == "order_id_present":
            cleaned[key] = bool(item)
        else:
            text = sanitize_kis_text(item)
            if text:
                cleaned[key] = text
    return cleaned


def format_kis_error(label: str, diagnostics: JsonObject, fallback: str = "") -> str:
    parts = [f"{label} error"]
    if diagnostics.get("http_status") not in (None, ""):
        parts.append(f" {diagnostics['http_status']}")
    detail = []
    for key in ("rt_cd", "msg_cd", "msg1"):
        if diagnostics.get(key):
            detail.append(f"{key}={diagnostics[key]}")
    if detail:
        parts.append(": " + " ".join(detail))
    elif fallback:
        parts.append(f": {sanitize_kis_text(fallback)}")
    return "".join(parts) if len(parts) > 1 else f"{label} error"


def order_ids_present(payload: JsonObject) -> bool:
    if any(payload.get(key) for key in ("ODNO", "odno", "order_id", "id")):
        return True
    output = payload.get("output")
    rows = output if isinstance(output, list) else [output]
    for row in rows:
        if isinstance(row, dict) and any(row.get(key) for key in ("ODNO", "odno", "order_id", "id")):
            return True
    return False


def _request_body(request: Request) -> JsonObject:
    raw = request.data
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        key: value
        for key, value in payload.items()
        if str(key).lower().replace("-", "_") not in _SECRET_KEYS
    }
