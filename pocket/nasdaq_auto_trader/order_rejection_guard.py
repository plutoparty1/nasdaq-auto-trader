"""Persist broker-entry rejection cooldowns so a rejected order cannot spam KIS."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .brokers.kis_diagnostics import public_diagnostics
from .market_hours import EASTERN

COOLDOWN = timedelta(minutes=30)
CONSECUTIVE_LIMIT = 3
JsonObject = dict[str, Any]


def idle_rejection_state() -> JsonObject:
    return {
        "market_date": "",
        "consecutive": 0,
        "circuit_open": False,
        "symbols": {},
        "last_rejection": {},
    }


class OrderRejectionGuard:
    def __init__(self, path: Path | None) -> None:
        self.path = path

    def snapshot(self) -> JsonObject:
        return self._read()

    def buy_block_reason(self, symbol: str, now: datetime) -> str:
        state = self._normalized(now)
        if state["circuit_open"]:
            return "broker_rejection_circuit_open"
        until = str((state.get("symbols") or {}).get(symbol.upper(), ""))
        if until:
            try:
                expires = datetime.fromisoformat(until)
            except ValueError:
                expires = None
            if expires is not None and now < expires:
                return "broker_rejection_cooldown"
        return ""

    def record_buy_rejection(self, symbol: str, now: datetime, diagnostics: JsonObject | None = None) -> JsonObject:
        state = self._normalized(now)
        consecutive = int(state.get("consecutive") or 0) + 1
        symbols = dict(state.get("symbols") or {})
        symbols[symbol.upper()] = (now + COOLDOWN).isoformat()
        last = public_diagnostics(diagnostics or {})
        last["symbol"] = symbol.upper()
        last["side"] = last.get("side") or "buy"
        state.update({
            "consecutive": consecutive,
            "circuit_open": consecutive >= CONSECUTIVE_LIMIT,
            "symbols": symbols,
            "last_rejection": last,
        })
        self._write(state)
        return state

    def record_buy_success(self, now: datetime) -> None:
        state = self._normalized(now)
        if state.get("consecutive") or state.get("circuit_open"):
            state["consecutive"] = 0
            state["circuit_open"] = False
            self._write(state)

    def _normalized(self, now: datetime) -> JsonObject:
        state = self._read()
        market_date = now.astimezone(EASTERN).date().isoformat()
        if state.get("market_date") != market_date:
            state = idle_rejection_state()
            state["market_date"] = market_date
        return state

    def _read(self) -> JsonObject:
        if self.path is None or not self.path.exists():
            return idle_rejection_state()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return idle_rejection_state()
        if not isinstance(payload, dict):
            return idle_rejection_state()
        state = idle_rejection_state()
        state.update({
            "market_date": str(payload.get("market_date") or ""),
            "consecutive": int(payload.get("consecutive") or 0),
            "circuit_open": bool(payload.get("circuit_open")),
            "symbols": payload.get("symbols") if isinstance(payload.get("symbols"), dict) else {},
            "last_rejection": public_diagnostics(payload.get("last_rejection") or {}),
        })
        return state

    def _write(self, state: JsonObject) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        temporary.replace(self.path)


def rejection_guard_path(session_path: Path | None) -> Path | None:
    if session_path is None:
        return None
    return Path(session_path).with_name("order-rejection-guard.json")
