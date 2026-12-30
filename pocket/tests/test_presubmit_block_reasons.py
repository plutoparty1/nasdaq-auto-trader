from __future__ import annotations

from pathlib import Path

from nasdaq_auto_trader.ai_quant_lab.audit_logger import NullAuditLogger
from nasdaq_auto_trader.automatic_order_audit import AutomaticOrderAuditor
from nasdaq_auto_trader.automatic_order_types import AutomaticOrderContext, AutomaticOrderPermit
from nasdaq_auto_trader.order_block_reasons import korean_block_reason
from nasdaq_auto_trader.session_claims import SignalKey
from nasdaq_auto_trader.trading_session_store import TradingSessionStore


def test_korean_messages_cover_presubmit_holds() -> None:
    assert "30분" in korean_block_reason("broker_rejection_cooldown")
    assert "$35" in korean_block_reason("automatic_order_capacity_changed")
    assert "해외 ETP" in korean_block_reason("overseas_etp_buy_excluded")
    assert korean_block_reason("") != "broker_response_not_submitted"


def test_finish_logs_specific_presubmit_reason_not_generic_broker_miss(tmp_path: Path) -> None:
    store = TradingSessionStore(tmp_path / "session.json")
    key = SignalKey("2026-12-23", "test", "v1", "SPYM", "buy", "core-entry")
    assert store.claim(key).granted
    audit = NullAuditLogger()
    context = AutomaticOrderContext(
        "test", "v1", "test", "test", "2026-12-23", "test", "live", "core-entry",
        0, 0, 0, False, False, True,
    )
    AutomaticOrderAuditor(audit, store).finish(
        AutomaticOrderPermit(key, context, 0.0),
        {"status": "blocked"},
    )
    blocked = [event for event in audit.events if event.event_type == "automatic_order_blocked"]
    assert blocked[0].payload["reason"] == "pre_submit_block_reason_missing"
    assert blocked[0].payload["reason"] != "broker_response_not_submitted"
    assert "제출 전" in blocked[0].payload["reason_ko"]


def test_finish_keeps_capacity_reason_and_korean_message(tmp_path: Path) -> None:
    store = TradingSessionStore(tmp_path / "session.json")
    key = SignalKey("2026-12-23", "test", "v1", "SPYM", "buy", "core-entry")
    assert store.claim(key).granted
    audit = NullAuditLogger()
    context = AutomaticOrderContext(
        "test", "v1", "test", "test", "2026-12-23", "test", "live", "core-entry",
        0, 0, 0, False, False, True,
    )
    AutomaticOrderAuditor(audit, store).finish(
        AutomaticOrderPermit(key, context, 0.0),
        {"status": "blocked", "reason": "automatic_order_capacity_changed"},
    )
    blocked = [event for event in audit.events if event.event_type == "automatic_order_blocked"]
    assert blocked[0].payload["reason"] == "automatic_order_capacity_changed"
    assert "$35" in blocked[0].payload["reason_ko"]
