"""Bounded, explicitly armed recurring operation; never enabled by installation."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .market_hours import EASTERN, NASDAQ, regular_market_session
from .pocket_start_diagnostics import REASON_CODES, UNKNOWN_REASON, record_start_blockers

CONSENT_MARK = "user_confirmed_recurring_regular_sessions_v1"
# Evidence only. None of these codes feed any trading, consent or order decision.
CONSENT_ABNORMAL = frozenset({"consent_unreadable", "consent_invalid", "consent_period_invalid"})
REVOKE_REASONS = frozenset({
    "unspecified", "binding_changed", "consent_expired", "consent_not_yet_valid", "settings_changed",
    "period_start_failed", "user_turned_off", "fee_profile_changed",
    "authorization_condition_changed", "operating_error",
})
# Reasons that are certain the moment they are seen. Others wait out a short grace
# so the normal one-minute start-up after the opening bell is not reported.
DEFINITE_UNMONITORED = frozenset({"consent_missing", "consent_unreadable", "consent_invalid",
                                  "consent_period_invalid", "consent_expired", "consent_revoked"} | REVOKE_REASONS)
UNMONITORED_GRACE = timedelta(minutes=5)
AUDIT_SCAN_BYTES = 512 * 1024


def idle_unmonitored():
    return {"active": False, "symbols": [], "reason": "", "consent_state": "", "blockers": [],
            "since": "", "checked_at": ""}


def next_open(now):
    schedule = NASDAQ.schedule(start_date=now.astimezone(EASTERN).date(),
                              end_date=(now + timedelta(days=15)).date())
    future = schedule[schedule["market_close"] > now]
    return "" if future.empty else future.iloc[0]["market_open"].isoformat()


class RecurringOperation:
    def __init__(self, path: Path, service, clock=lambda: datetime.now(UTC)):
        self.path, self.service, self.clock = path, service, clock
        self.next_check = datetime.min.replace(tzinfo=UTC)
        self.message = "자동운용 꺼짐"
        self.next_open_at = ""
        self.blockers = []
        self.last_read_reason = ""
        self.last_revoke_reason = ""
        self.unmonitored = idle_unmonitored()
        self._stopped = None
        self._pending = ("", None)
        self._logged = set()

    def inspect(self):
        """Return (consent, reason). ``reason`` is "" for a valid consent and otherwise says
        why the consent is unusable. Never raises and never changes any file."""
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, "consent_missing"
        except (OSError, UnicodeError):
            return {}, "consent_unreadable"
        except ValueError:
            return {}, "consent_invalid"
        try:
            if not isinstance(value, dict):
                return {}, "consent_invalid"
            if value.get("enabled") is not True:
                return {}, "consent_disabled"
            if value.get("consent") != CONSENT_MARK:
                return {}, "consent_invalid"
            start = datetime.fromisoformat(value["started_at"])
            end = datetime.fromisoformat(value["expires_at"])
            if start.tzinfo and end.tzinfo and timedelta(0) < end - start <= timedelta(days=30):
                return value, ""
            return {}, "consent_period_invalid"
        except (ValueError, TypeError, KeyError):
            return {}, "consent_invalid"

    def read(self):
        value, reason = self.inspect()
        self.last_read_reason = reason
        return value

    def write(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)

    def arm(self, binding, period=None):
        now = self.clock()
        self.write({"enabled": True, "started_at": now.isoformat(),
                    "expires_at": period['expires_at'] if period else (now + timedelta(days=30)).isoformat(),
                    "consent_id": uuid.uuid4().hex,
                    "period_id": period['id'] if period else None,
                    "binding": binding, "consent": "user_confirmed_recurring_regular_sessions_v1"})
        self.next_check = now
        self.message = "미국 정규장 시작 대기"
        return self.read()

    def revoke(self, reason="unspecified"):
        reason = reason if reason in REVOKE_REASONS else "unspecified"
        had_consent = bool(self.inspect()[0])
        self.write({"enabled": False})
        self.message = "자동운용 꺼짐"
        self.blockers = []
        if had_consent:
            # Evidence only: why a valid consent stopped being valid.
            self.last_revoke_reason = reason
            self._append_audit({"at": self.clock().isoformat(), "authority": "recurring_consent_monitor",
                                "status": "consent_revoked", "reason": reason})

    def _append_audit(self, record):
        try:
            with self.path.with_name("recurring-starts.jsonl").open("a", encoding="utf-8") as audit:
                audit.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            return True
        except (OSError, ValueError):
            return False

    def _audit_records(self):
        path = self.path.with_name("recurring-starts.jsonl")
        try:
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > AUDIT_SCAN_BYTES:
                    handle.seek(size - AUDIT_SCAN_BYTES)
                    handle.readline()
                raw = handle.read()
        except OSError:
            return []
        records = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                records.append(item)
        return records

    def _market_day(self, now):
        return now.astimezone(EASTERN).date().isoformat()

    def _log_once(self, now, record):
        """Append at most one record per (US market date, status, reason), across restarts."""
        key = (self._market_day(now), record["status"], record["reason"])
        if key in self._logged:
            return False
        for item in self._audit_records():
            try:
                at = datetime.fromisoformat(str(item.get("at")))
            except ValueError:
                continue
            if (at.tzinfo and self._market_day(at) == key[0] and item.get("status") == key[1]
                    and item.get("reason") == key[2]):
                self._logged.add(key)
                return False
        self._logged.add(key)
        return self._append_audit({"at": now.astimezone(UTC).isoformat(),
                                   "authority": "recurring_consent_monitor", **record})

    def _revoke_reason(self):
        if self.last_revoke_reason:
            return self.last_revoke_reason
        for item in reversed(self._audit_records()):
            if item.get("status") == "consent_revoked" and item.get("reason") in REVOKE_REASONS:
                return item["reason"]
        return "consent_revoked"

    def observe_unmonitored(self, symbols, running):
        """Evidence only: positions are held in a regular session but nothing watches them.

        Never places, cancels or changes orders, never alters consent, never raises.
        """
        try:
            self._observe_unmonitored(symbols, running)
        except Exception:
            pass
        return dict(self.unmonitored)

    def _observe_unmonitored(self, symbols, running):
        now = self.clock()
        held = sorted({str(symbol) for symbol in (symbols or ()) if symbol})
        if not held or running or not regular_market_session(now).is_open:
            self._pending = ("", None)
            self.unmonitored = idle_unmonitored()
            return
        value, why = self.inspect()
        blockers = [code if code in REASON_CODES else UNKNOWN_REASON for code in self.blockers][:8]
        if why == "consent_disabled":
            reason = self._revoke_reason()
        elif why:
            reason = why
        elif now >= datetime.fromisoformat(value["expires_at"]):
            reason = "consent_expired"
        elif callable(self._stopped) and self._stopped():
            reason = "user_turned_off"
        elif blockers:
            reason = "start_blocked"
        else:
            reason = "session_not_running"
        if self._pending[0] != reason:
            self._pending = (reason, now)
        since = self._pending[1]
        if reason not in DEFINITE_UNMONITORED and now - since < UNMONITORED_GRACE:
            self.unmonitored = idle_unmonitored()
            return
        self.unmonitored = {"active": True, "symbols": held, "reason": reason, "consent_state": why or "valid",
                            "blockers": blockers, "since": since.astimezone(UTC).isoformat(),
                            "checked_at": now.astimezone(UTC).isoformat()}
        self._log_once(now, {"status": "unmonitored_positions", "reason": reason, "symbols": held,
                             "consent_state": why or "valid", "blockers": blockers})

    def status(self):
        value = self.read()
        expired = bool(value and self.clock() >= datetime.fromisoformat(value["expires_at"]))
        enabled = bool(value and not expired)
        return {"enabled": enabled, "expires_at": value.get("expires_at", ""),
                "expired_at": value["expires_at"] if expired else "",
                "message": self.message, "next_open_at": self.next_open_at,
                "blockers": self.blockers, "unmonitored_positions": dict(self.unmonitored)}

    def tick(self, stopped, loss_block):
        self._stopped = stopped
        value, why = self.inspect()
        self.last_read_reason, now = why, self.clock()
        if why in CONSENT_ABNORMAL:
            # Previously silent: a consent file that exists but is unusable.
            self._log_once(now, {"status": "consent_unavailable", "reason": why})
        if not value or stopped():
            if self.service.controller.state == "running":
                self.service.shutdown()
            return
        if now < datetime.fromisoformat(value["started_at"]):
            self.service.shutdown()
            self.revoke("consent_not_yet_valid")
            return
        if now >= datetime.fromisoformat(value["expires_at"]):
            self.service.shutdown()
            self.revoke("consent_expired")
            self.message = "30일 자동운용 기간이 끝났습니다."
            return
        if now < self.next_check:
            return
        self.next_check = now + timedelta(seconds=60)
        if asdict(self.service._current_binding()) != value.get("binding"):
            self.service.shutdown()
            self.revoke("binding_changed")
            self.message = "설정·수수료·프로그램 변경으로 꺼졌습니다. 다시 켜 주세요."
            return
        session = regular_market_session(now)
        self.next_open_at = next_open(now)
        if not session.is_open:
            if self.service.controller.state == "running":
                self.service.shutdown()
            self.message = "미국 정규장 시작 대기"
            self.blockers = []
            return
        if self.service.controller.state == "running":
            self.message = "미국 정규장 자동운용 중"
            return
        checked = self.service.prepare_start()
        self.blockers = list(checked.get("blockers", []))
        reason = loss_block()
        if reason:
            self.blockers.append(reason)
        if self.blockers or stopped():
            record_start_blockers(self.path, now, self.blockers)
            self.message = "조건 미충족 · 주문 보류 (1분마다 재확인)"
            return
        # Each daily receipt is issued under the saved recurring user consent;
        # existing strategy, ownership, fees, daily attempt and order gates still apply.
        if asdict(self.service._current_binding()) != value.get("binding"):
            self.revoke("binding_changed")
            return
        from .live_session_authorization import LIVE_SESSION_CONFIRMATION
        result = self.service.confirm_start(LIVE_SESSION_CONFIRMATION, checked["review_digest"])
        with self.path.with_name("recurring-starts.jsonl").open("a", encoding="utf-8") as audit:
            audit.write(json.dumps({"at": now.isoformat(), "authority": "saved_recurring_user_consent",
                                   "consent_id": value.get("consent_id", ""),
                                   "status": result.get("status", "blocked")}) + "\n")
        self.blockers = result.get("blockers") or ([] if result.get("status") == "running" else [result.get("reason", "start_blocked")])
        record_start_blockers(self.path, now, self.blockers)
        self.message = "미국 정규장 자동운용 중" if not self.blockers else "조건 미충족 · 주문 보류 (1분마다 재확인)"
