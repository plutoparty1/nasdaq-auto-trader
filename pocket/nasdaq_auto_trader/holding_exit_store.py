"""Persistent observation state. Does not own, authorize or submit orders."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path

from .file_lock import exclusive_file_lock
from .market_hours import EASTERN, NASDAQ
from .models import TradeDecision


class HoldingExitStore:
    def __init__(self, path: Path, account_digest: str):
        self.path, self.account_digest = path, account_digest

    def _read(self):
        if not self.path.exists():
            return {"schema_version": 1, "account_digest": self.account_digest, "positions": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("account_digest") != self.account_digest
                or not isinstance(data.get("positions"), dict)):
            raise ValueError("holding_exit_state_invalid")
        for symbol, row in data["positions"].items():
            if not isinstance(symbol, str) or not isinstance(row, dict):
                raise ValueError("holding_exit_state_invalid")
            identity = row.get("identity")
            if (not isinstance(identity, list) or len(identity) != 2
                    or any(isinstance(value, bool) or not isinstance(value, (int, float))
                           or not isfinite(value) or value <= 0 for value in identity)
                    or type(row.get("confirmations")) is not int or row["confirmations"] < 0
                    or not isinstance(row.get("entry_date"), str)
                    or not isinstance(row.get("last_signal_date"), str)):
                raise ValueError("holding_exit_state_invalid")
            date.fromisoformat(row["entry_date"])
            if row["last_signal_date"]:
                date.fromisoformat(row["last_signal_date"])
        return data

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as output:
            json.dump(data, output, allow_nan=False, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, self.path)

    def entry_date(self, symbol):
        with exclusive_file_lock(self.path.with_suffix(".lock"), 2):
            row = self._read()["positions"].get(symbol)
            return row["entry_date"] if row else None

    def reconcile(self, positions, now: datetime, entry_dates=None):
        """Initialize once; retain entry day across process restarts and remove flat positions."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self.path.with_suffix(".lock"), 2):
            data = self._read()
            previous = data["positions"]
            rows = {}
            today = now.astimezone(EASTERN).date().isoformat()
            for symbol, position in positions.items():
                old = previous.get(symbol)
                identity = [position.avg_entry_price, position.qty]
                if old and old.get("identity") == identity:
                    rows[symbol] = old
                else:
                    entered = (entry_dates or {}).get(symbol, today)
                    date.fromisoformat(entered)
                    if entered > today:
                        raise ValueError("holding_entry_date_future")
                    rows[symbol] = {"identity": identity, "entry_date": entered,
                                    "last_signal_date": "", "confirmations": 0}
            data["positions"] = rows
            self._write(data)

    def apply(self, decision: TradeDecision, now: datetime, confirmation_sessions: int):
        # Emergency loss protection bypasses observation, including damaged state.
        if decision.action == "sell" and "fixed_stop_loss" in decision.reasons:
            return decision, {"classification": "emergency", "reason": "fixed_stop_loss"}
        with exclusive_file_lock(self.path.with_suffix(".lock"), 2):
            data = self._read()
            row = data["positions"].get(decision.symbol)
            if not row:
                raise ValueError("holding_entry_state_missing")
            today = now.astimezone(EASTERN).date()
            entered = date.fromisoformat(row["entry_date"])
            if row["last_signal_date"] > today.isoformat():
                raise ValueError("holding_signal_date_future")
            reason = ""
            if decision.action != "sell":
                row["last_signal_date"], row["confirmations"] = "", 0
            elif today <= entered:
                row["last_signal_date"], row["confirmations"] = "", 0
                reason = "entry_day_observation"
            else:
                schedule = NASDAQ.schedule(start_date=today - timedelta(days=20), end_date=today)
                if today.isoformat() not in [stamp.date().isoformat() for stamp in schedule.index]:
                    return TradeDecision(decision.symbol, "hold", decision.score, decision.latest_price,
                                         [*decision.reasons, "holding_nontrading_day"]), {"reason": "holding_nontrading_day"}
                prior_dates = [stamp.date().isoformat() for stamp in schedule.index if stamp.date() < today]
                prior_day = prior_dates[-1] if prior_dates else ""
                last = row["last_signal_date"]
                if last != today.isoformat():
                    row["confirmations"] = row["confirmations"] + 1 if last == prior_day else 1
                    row["last_signal_date"] = today.isoformat()
                if row["confirmations"] < confirmation_sessions:
                    reason = "normal_exit_confirmation_pending"
            self._write(data)
            evidence = {"classification": "normal", "entry_date": row["entry_date"],
                        "signal_date": row["last_signal_date"], "confirmations": row["confirmations"],
                        "required_confirmations": confirmation_sessions, "reason": reason or "confirmed_or_no_exit"}
            if reason:
                decision = TradeDecision(decision.symbol, "hold", decision.score, decision.latest_price,
                                         [*decision.reasons, reason], decision.risk_per_share)
            return decision, evidence
