"""Record why the automatic buy-candidate set is empty for a session.

The activity-check panel must show this even when an uncertain order record
is also present. Selection itself is unchanged; this module only explains it.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .etf_core_mode import core_symbols, etf_core_enabled
from .market_hours import EASTERN
from .overseas_etp import is_overseas_etp, overseas_etp_buys_allowed
from .strategy_config import StrategyConfig

SESSION_FILE = "buy-candidate-session.json"
ZERO_CANDIDATE_CODE = "zero_buy_candidates"
ETF_CORE_ETP_BAN = "etf_core_whitelist_blocked_by_overseas_etp_ban"
OVERSEAS_ETP_FILTER = "overseas_etp_buy_excluded"
ELIGIBILITY_EMPTY = "entry_eligibility_no_candidates"


def session_reason_path(session_path: Path | None) -> Path | None:
    if session_path is None:
        return None
    return Path(session_path).with_name(SESSION_FILE)


def _eastern_date(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(EASTERN).date().isoformat()


def _core_whitelist_blocked_by_etp_ban(strategy: StrategyConfig | None) -> bool:
    if strategy is None or not etf_core_enabled(strategy) or overseas_etp_buys_allowed(strategy):
        return False
    symbols = core_symbols(strategy)
    return bool(symbols) and all(is_overseas_etp(symbol, strategy) for symbol in symbols)


def explain_zero_buy_candidates(
    strategy: StrategyConfig | None,
    report: Any = None,
) -> dict[str, Any]:
    """Return a structured empty-candidate reason. Never places orders."""
    warnings = tuple(getattr(report, "warnings", ()) or ())
    blocked = tuple(getattr(report, "blocked_reasons", ()) or ())
    selected = tuple(getattr(report, "selected_symbols", ()) or ())
    filters: list[str] = []
    if _core_whitelist_blocked_by_etp_ban(strategy):
        allowed = ", ".join(sorted(core_symbols(strategy))) if strategy is not None else "SPYM"
        message = f"매수 후보 0개: ETF 코어 모드({allowed}만 허용) + 해외 ETP 매수 금지"
        return {
            "code": ZERO_CANDIDATE_CODE,
            "reason": ETF_CORE_ETP_BAN,
            "message_ko": message,
            "candidate_count": 0,
            "filters": [ETF_CORE_ETP_BAN, OVERSEAS_ETP_FILTER],
            "selected_symbols": list(selected),
        }
    if OVERSEAS_ETP_FILTER in blocked or any(
        str(item).startswith(f"{OVERSEAS_ETP_FILTER}:") for item in warnings
    ):
        filters.append(OVERSEAS_ETP_FILTER)
    if etf_core_enabled(strategy) if strategy is not None else False:
        filters.append("etf_core_mode")
    for item in blocked:
        text = str(item)
        if text and text not in filters:
            filters.append(text)
    if not filters:
        filters.append(ELIGIBILITY_EMPTY)
    detail = ", ".join(filters)
    return {
        "code": ZERO_CANDIDATE_CODE,
        "reason": filters[0],
        "message_ko": f"매수 후보 0개: {detail}",
        "candidate_count": 0,
        "filters": filters,
        "selected_symbols": list(selected),
        "blocked_reasons": [str(item) for item in blocked],
    }


def record_session_buy_candidates(
    session_path: Path | None,
    *,
    now: datetime,
    selected_symbols: tuple[str, ...] | list[str],
    strategy: StrategyConfig | None,
    report: Any = None,
) -> dict[str, Any] | None:
    path = session_reason_path(session_path)
    if path is None:
        return None
    selected = tuple(str(symbol) for symbol in selected_symbols)
    payload: dict[str, Any] = {
        "market_date": _eastern_date(now),
        "checked_at": now.isoformat(),
        "candidate_count": len(selected),
        "selected_symbols": list(selected),
    }
    if not selected:
        payload.update(explain_zero_buy_candidates(strategy, report))
        payload["candidate_count"] = 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return payload
    return payload


def load_session_buy_candidates(session_path: Path | None) -> dict[str, Any]:
    path = session_reason_path(session_path)
    if path is None or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return payload if isinstance(payload, dict) else {}
