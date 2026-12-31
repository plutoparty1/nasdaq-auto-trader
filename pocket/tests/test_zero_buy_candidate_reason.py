from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from nasdaq_auto_trader.buy_candidate_reason import (
    ETF_CORE_ETP_BAN,
    explain_zero_buy_candidates,
    record_session_buy_candidates,
)
from nasdaq_auto_trader.session_claims import ClaimStatus, SignalKey
from nasdaq_auto_trader.strategy_config import StrategyConfig
from nasdaq_auto_trader.trading_activity_health import trading_activity_summary
from nasdaq_auto_trader.trading_session_store import TradingSessionStore


NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)


def test_etf_core_whitelist_and_etp_ban_explain_zero_candidates() -> None:
    strategy = replace(StrategyConfig(), etf_core_mode_enabled=True, allow_overseas_etp_buys=False)
    reason = explain_zero_buy_candidates(strategy)
    assert reason["reason"] == ETF_CORE_ETP_BAN
    assert reason["candidate_count"] == 0
    assert "매수 후보 0개" in reason["message_ko"]
    assert "ETF 코어 모드" in reason["message_ko"]
    assert "SPYM" in reason["message_ko"]
    assert "해외 ETP 매수 금지" in reason["message_ko"]


def test_other_filters_record_structured_zero_candidate_reason() -> None:
    report = type("Report", (), {
        "selected_symbols": (),
        "warnings": ("entry_risk_capacity:AAPL",),
        "blocked_reasons": ("entry_eligibility_no_candidates",),
    })()
    reason = explain_zero_buy_candidates(StrategyConfig(), report)
    assert reason["code"] == "zero_buy_candidates"
    assert reason["message_ko"].startswith("매수 후보 0개:")
    assert "entry_eligibility_no_candidates" in reason["filters"]


def test_activity_panel_shows_zero_candidates_beside_uncertain_warning(tmp_path: Path) -> None:
    store = TradingSessionStore(tmp_path / "trading_session.json")
    key = SignalKey("2026-12-24", "auto", "v1", "SPYM", "buy", "sig")
    store.claim(key)
    store.complete(key, ClaimStatus.UNCERTAIN)
    strategy = replace(StrategyConfig(), etf_core_mode_enabled=True)
    record_session_buy_candidates(
        store.path, now=NOW, selected_symbols=(), strategy=strategy,
    )
    summary = trading_activity_summary(
        store.path, tmp_path / "missing-audit.jsonl", automatic_enabled=True, now=NOW,
    )
    codes = [alert["code"] for alert in summary["alerts"]]
    assert "zero_buy_candidates" in codes
    assert "uncertain_claim_pending" in codes
    assert codes.index("zero_buy_candidates") < codes.index("uncertain_claim_pending")
    assert any("매수 후보 0개" in line and "해외 ETP 매수 금지" in line for line in summary["why_not_trading"])
    assert summary["buy_candidates"]["reason"] == ETF_CORE_ETP_BAN
