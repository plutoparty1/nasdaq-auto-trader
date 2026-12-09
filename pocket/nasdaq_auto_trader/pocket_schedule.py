"""Bounded, explicitly armed recurring operation; never enabled by installation."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .market_hours import EASTERN, NASDAQ, regular_market_session
from .pocket_start_diagnostics import record_start_blockers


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

    def read(self):
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            start = datetime.fromisoformat(value["started_at"])
            end = datetime.fromisoformat(value["expires_at"])
            if (value.get("enabled") is True and value.get("consent") == "user_confirmed_recurring_regular_sessions_v1" and start.tzinfo and end.tzinfo
                    and timedelta(0) < end - start <= timedelta(days=30)):
                return value
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return {}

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

    def revoke(self):
        self.write({"enabled": False})
        self.message = "자동운용 꺼짐"
        self.blockers = []

    def status(self):
        value = self.read()
        expired = bool(value and self.clock() >= datetime.fromisoformat(value["expires_at"]))
        enabled = bool(value and not expired)
        return {"enabled": enabled, "expires_at": value.get("expires_at", ""),
                "expired_at": value["expires_at"] if expired else "",
                "message": self.message, "next_open_at": self.next_open_at,
                "blockers": self.blockers}

    def tick(self, stopped, loss_block):
        value, now = self.read(), self.clock()
        if not value or stopped():
            if self.service.controller.state == "running":
                self.service.shutdown()
            return
        if now < datetime.fromisoformat(value["started_at"]):
            self.service.shutdown()
            self.revoke()
            return
        if now >= datetime.fromisoformat(value["expires_at"]):
            self.service.shutdown()
            self.revoke()
            self.message = "30일 자동운용 기간이 끝났습니다."
            return
        if now < self.next_check:
            return
        self.next_check = now + timedelta(seconds=60)
        if asdict(self.service._current_binding()) != value.get("binding"):
            self.service.shutdown()
            self.revoke()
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
            self.revoke()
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
