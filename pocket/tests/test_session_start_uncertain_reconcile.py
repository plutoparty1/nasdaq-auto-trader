from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nasdaq_auto_trader.session_claims import ClaimStatus, SignalKey
from nasdaq_auto_trader.trading_session_store import TradingSessionStore
from nasdaq_auto_trader.uncertain_claim_reconcile import reconcile_stale_uncertain_buy_claims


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
        self.history_calls = 0

    def list_open_orders(self):
        if self.fail:
            raise OSError("offline")
        return list(self.open)

    def list_order_history(self, start, end):
        self.history_calls += 1
        if self.fail:
            raise OSError("offline")
        return list(self.history)

    def submit_order(self, order):
        self.submitted.append(order)
        raise AssertionError("reconcile must not submit orders")


class _Audit:
    def __init__(self):
        self.events = []

    def append(self, event):
        self.events.append(event)
        return True


class _Guard:
    def __init__(self, store, audit):
        self.session_store = store
        self.audit = audit


class _Engine:
    def __init__(self, store, broker, audit):
        self.automatic_order_guard = _Guard(store, audit)
        self.broker = broker

    def _clock(self):
        return datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)


def _store_with_uncertain(tmp_path: Path, market_date="2026-12-24"):
    store = TradingSessionStore(tmp_path / "trading_session.json")
    key = SignalKey(market_date, "auto", "v1", "SPYM", "buy", "sig")
    store.claim(key)
    store.complete(key, ClaimStatus.UNCERTAIN)
    return store, key


def test_session_start_reconcile_resolves_when_broker_has_no_buy(tmp_path: Path) -> None:
    store, key = _store_with_uncertain(tmp_path)
    broker = _Broker(history=[_History("1", "SLN", "sell", filled_quantity=1.0)])
    audit = _Audit()
    summary = reconcile_stale_uncertain_buy_claims(
        _Engine(store, broker, audit), trigger="regular_session_start",
    )
    assert summary["reason"] == "resolved_no_broker_buy_evidence"
    assert summary["trigger"] == "regular_session_start"
    assert store.lookup_claim(key).status is ClaimStatus.REJECTED
    assert broker.submitted == []
    assert audit.events[-1].event_type == "uncertain_buy_claim_reconciled"
    assert audit.events[-1].payload["trigger"] == "regular_session_start"


def test_app_start_reconcile_keeps_block_when_broker_query_fails(tmp_path: Path) -> None:
    store, key = _store_with_uncertain(tmp_path)
    audit = _Audit()
    summary = reconcile_stale_uncertain_buy_claims(
        _Engine(store, _Broker(fail=True), audit), trigger="app_start",
    )
    assert summary["reason"] == "broker_history_unavailable"
    assert store.lookup_claim(key).status is ClaimStatus.UNCERTAIN
    assert audit.events[-1].payload["reason"] == "broker_history_unavailable"
    assert audit.events[-1].payload["trigger"] == "app_start"


def test_session_start_does_not_need_an_order_attempt(tmp_path: Path) -> None:
    store, key = _store_with_uncertain(tmp_path)
    broker = _Broker()
    reconcile_stale_uncertain_buy_claims(_Engine(store, broker, _Audit()), trigger="regular_session_start")
    assert broker.history_calls == 1
    assert store.lookup_claim(key).status is ClaimStatus.REJECTED
    assert broker.submitted == []
