from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nasdaq_auto_trader.session_claims import ClaimStatus, SignalKey
from nasdaq_auto_trader.trading_session_store import TradingSessionStore
from nasdaq_auto_trader.uncertain_claim_reconcile import reconcile_stale_uncertain_buy_claims
from nasdaq_auto_trader.trading_activity_health import trading_activity_summary


@dataclass
class _History:
    order_id: str
    symbol: str
    side: str
    quantity: float = 1.0
    filled_quantity: float = 0.0
    average_fill_price: float = 0.0


class _Broker:
    def __init__(self, history=(), open_orders=(), fail=False):
        self.history = list(history)
        self.open = list(open_orders)
        self.fail = fail
        self.submitted = []

    def list_open_orders(self):
        if self.fail:
            raise OSError("offline")
        return list(self.open)

    def list_order_history(self, start, end):
        if self.fail:
            raise OSError("offline")
        return list(self.history)

    def submit_order(self, order):  # pragma: no cover - must never be called
        self.submitted.append(order)
        raise AssertionError("reconcile must not submit orders")


class _Guard:
    def __init__(self, store):
        self.session_store = store
        self.audit = None


class _Engine:
    def __init__(self, store, broker):
        self.automatic_order_guard = _Guard(store)
        self.broker = broker

    def _clock(self):
        return datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)


def _store_with_uncertain(tmp_path: Path, market_date="2026-12-24") -> tuple[TradingSessionStore, SignalKey]:
    store = TradingSessionStore(tmp_path / "trading_session.json")
    key = SignalKey(market_date, "builtin_ai_volatility_target", "v5", "SPYM", "buy",
                    "20261223@2026-12-24T14:30:00+00:00")
    store.claim(key)
    store.complete(key, ClaimStatus.UNCERTAIN)
    return store, key


def _status(store, key):
    return store.lookup_claim(key).status


def test_stale_uncertain_buy_resolved_when_broker_shows_no_buy(tmp_path):
    store, key = _store_with_uncertain(tmp_path)
    broker = _Broker(history=[_History("1", "SLN", "sell", filled_quantity=1.0)])
    summary = reconcile_stale_uncertain_buy_claims(_Engine(store, broker))
    assert summary["reason"] == "resolved_no_broker_buy_evidence"
    assert _status(store, key) is ClaimStatus.REJECTED
    assert broker.submitted == []


def test_uncertain_buy_kept_when_broker_history_has_buy(tmp_path):
    store, key = _store_with_uncertain(tmp_path)
    summary = reconcile_stale_uncertain_buy_claims(
        _Engine(store, _Broker(history=[_History("9", "SPYM", "buy", filled_quantity=1.0)])))
    assert summary["reason"] == "broker_buy_order_in_history"
    assert _status(store, key) is ClaimStatus.UNCERTAIN


def test_uncertain_buy_kept_when_open_orders_exist(tmp_path):
    store, key = _store_with_uncertain(tmp_path)
    summary = reconcile_stale_uncertain_buy_claims(_Engine(store, _Broker(open_orders=[object()])))
    assert summary["reason"] == "broker_open_orders_present"
    assert _status(store, key) is ClaimStatus.UNCERTAIN


def test_uncertain_buy_kept_when_history_unavailable(tmp_path):
    store, key = _store_with_uncertain(tmp_path)
    summary = reconcile_stale_uncertain_buy_claims(_Engine(store, _Broker(fail=True)))
    assert summary["reason"] == "broker_history_unavailable"
    assert _status(store, key) is ClaimStatus.UNCERTAIN


def test_same_session_uncertain_claim_not_resolved(tmp_path):
    store, key = _store_with_uncertain(tmp_path, market_date="2026-12-28")
    summary = reconcile_stale_uncertain_buy_claims(_Engine(store, _Broker()))
    assert summary["reason"] == "uncertain_claim_from_current_session"
    assert _status(store, key) is ClaimStatus.UNCERTAIN


def test_resolved_claim_unblocks_new_automatic_orders(tmp_path):
    from nasdaq_auto_trader.session_safety_reservation import SafetyReservationRequest
    store, key = _store_with_uncertain(tmp_path)
    new_key = SignalKey("2026-12-28", "builtin_ai_volatility_target", "v5", "SPYM", "buy",
                        "20261224@2026-12-28T14:30:00+00:00")
    request = SafetyReservationRequest(
        market_date="2026-12-28", side="buy", timestamp="2026-12-28T14:30:00+00:00",
        max_daily_buy_count=0, max_daily_sell_count=0, cooldown_minutes=0,
        daily_loss_breached=False, daily_loss_state_unavailable=False,
        baseline_available=True, max_daily_order_count=0,
    )
    before = store.claim_and_reserve_safety(new_key, request)
    assert not before.granted and before.reason == "automatic_order_reconciliation_required"
    reconcile_stale_uncertain_buy_claims(_Engine(store, _Broker()))
    after = store.claim_and_reserve_safety(new_key, request)
    assert after.granted, after.reason


def _write_audit(path: Path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_activity_summary_reports_uncertain_claim_and_block_reason(tmp_path):
    store, _ = _store_with_uncertain(tmp_path)
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, [
        {"event_type": "automatic_order_submitted", "timestamp": "2026-12-21T14:30:27+00:00", "payload": {}},
        {"event_type": "operational_decision", "timestamp": "2026-12-28T15:00:00+00:00", "payload": {}},
        {"event_type": "automatic_order_blocked", "timestamp": "2026-12-28T14:30:49+00:00",
         "payload": {"reason": "automatic_order_reconciliation_required", "symbol": "SPYM", "side": "buy"}},
        {"event_type": "automatic_order_blocked", "timestamp": "2026-12-28T20:58:43+00:00",
         "payload": {"reason": "market_close_stop_active", "symbol": "SPYM", "side": "buy"}},
    ])
    summary = trading_activity_summary(store.path, audit, automatic_enabled=True,
                                       now=datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc))
    assert summary["uncertain_buy_claims"][0]["market_date"] == "2026-12-24"
    assert summary["last_order_blocked"]["reason"] == "automatic_order_reconciliation_required"
    codes = {a["code"] for a in summary["alerts"]}
    assert "uncertain_claim_pending" in codes
    assert "orders_blocked_recent_sessions" in codes
    assert summary["last_order_submitted_at"].startswith("2026-12-21")


def test_activity_summary_alerts_when_no_decisions_for_two_sessions(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, [
        {"event_type": "operational_decision", "timestamp": "2026-12-18T15:00:00+00:00", "payload": {}},
    ])
    summary = trading_activity_summary(tmp_path / "missing.json", audit, automatic_enabled=True,
                                       now=datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc))
    assert "no_decision_recent_sessions" in {a["code"] for a in summary["alerts"]}
    quiet = trading_activity_summary(tmp_path / "missing.json", audit, automatic_enabled=False,
                                     now=datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc))
    assert "no_decision_recent_sessions" not in {a["code"] for a in quiet["alerts"]}


def test_inactivity_alert_does_not_depend_on_holdings(tmp_path):
    """observe_unmonitored stays idle without holdings; this alert must still fire."""
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, [
        {"event_type": "operational_decision", "timestamp": "2026-12-18T15:00:00+00:00", "payload": {}},
    ])
    # No session claims and no positions are consulted by the summary at all.
    summary = trading_activity_summary(None, audit, automatic_enabled=True,
                                       now=datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc))
    assert "no_decision_recent_sessions" in {a["code"] for a in summary["alerts"]}
    assert summary["recent_sessions_checked"] == ["2026-12-28", "2026-12-24"]
