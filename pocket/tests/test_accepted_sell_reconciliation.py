"""An acknowledged exit remains exposed until broker history and holdings agree."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from nasdaq_auto_trader.automatic_order_pending import PendingOrderCheck, automatic_pending_order_block
from nasdaq_auto_trader.brokers.common import BrokerOrderRejected
from nasdaq_auto_trader.brokers.kis_reconciliation import KISOrderHistory
from nasdaq_auto_trader.models import OrderRequest, Position
from nasdaq_auto_trader.session_claims import AcceptedBuyReceipt, ClaimStatus, SignalKey
from nasdaq_auto_trader.trading_session_store import TradingSessionStore
from tests.auto_symbol_live_guard_fixtures import _LiveSellMarketData, _bars
from tests.test_automatic_pending_order_safety import PendingBroker, make_engine


FIRST = datetime(2026, 7, 13, 14, 30, tzinfo=UTC)


class LaggingBroker(PendingBroker):
    """Acknowledges a real-shaped KIS order; in these scenarios the open-orders view lags."""

    def submit_order(self, order):
        self.orders.append(order)
        return {"rt_cd": "0", "output": {"ODNO": str(len(self.orders)).zfill(10)}}


class SellMarket(_LiveSellMarketData):
    def __init__(self):
        self.now = FIRST
        self.positions = {"AAPL": Position("AAPL", 2, 478, 300)}

    def list_positions(self, refresh=False):
        return dict(self.positions)

    def get_stock_bars(self, symbols, *args, **kwargs):
        stamp = (self.now - timedelta(minutes=1)).isoformat()
        return {symbol: [replace(bar, timestamp=stamp) for bar in _bars(symbol)] for symbol in symbols}


@pytest.fixture
def acknowledged_exit(tmp_path):
    broker, market = LaggingBroker(), SellMarket()
    engine = make_engine(tmp_path, broker, market)
    engine._clock = lambda: market.now
    engine.run_once()
    assert [(order.symbol, order.side, order.qty) for order in broker.orders] == [("AAPL", "sell", 2)]
    market.now += timedelta(minutes=10)
    return engine, broker, market


def history(**changes):
    sample = KISOrderHistory(
        "0000000001", "AAPL", "sell", 2, 2, 239, status="filled", submitted_at=FIRST,
    )
    return replace(sample, **changes)


def sell_check(engine, symbol="AAPL", quantity=1):
    return automatic_pending_order_block(engine, OrderRequest(symbol, "sell", qty=quantity), 239)


@pytest.mark.parametrize("restart", [False, True])
def test_acknowledged_exit_does_not_resubmit_against_lagging_broker_snapshots(acknowledged_exit, tmp_path, restart):
    engine, broker, market = acknowledged_exit
    if restart:
        engine = make_engine(tmp_path, broker, market)
        engine._clock = lambda: market.now

    engine.run_once()

    assert len(broker.orders) == 1
    [(digest, receipt)] = engine.automatic_order_guard.session_store.load_sell_receipts()
    assert digest and receipt.order_id == "0000000001"
    assert receipt.initial_position_qty == receipt.planned_quantity == 2


@pytest.mark.parametrize("rows", [
    (),
    (history(order_id="0000000002"),),
    (history(side="buy"),),
    (history(symbol="MSFT"),),
    (history(status="unknown", filled_quantity=1),),
    (history(is_original_order=False),),
    (history(submitted_at=None),),
    (history(submitted_at=FIRST.replace(tzinfo=None)),),
    (history(submitted_at=FIRST-timedelta(days=1)),),
    (history(submitted_at=FIRST+timedelta(hours=1)),),
    (history(quantity=1, filled_quantity=1),),
    (history(), history()),
], ids=("missing", "wrong_id", "wrong_side", "wrong_symbol", "partial", "amendment", "missing_clock",
        "naive_clock", "different_day", "future_clock", "wrong_size", "duplicate_history"))
def test_ambiguous_broker_evidence_preserves_pending_exit(acknowledged_exit, rows):
    engine, broker, market = acknowledged_exit
    broker.history = rows
    # Give the apparent fill the expected balance. An unrelated or undated
    # history row must not become evidence merely because the balance agrees.
    market.positions.clear()
    if rows and rows[0].filled_quantity == 1:
        market.positions["AAPL"] = Position("AAPL", 1, 239, 300)
    block = sell_check(engine)
    assert not isinstance(block, PendingOrderCheck)
    assert engine.automatic_order_guard.session_store.load_sell_receipts()


@pytest.mark.parametrize("terminal", ["canceled", "rejected", "expired"])
def test_exact_terminal_unfilled_exit_can_retry_on_a_fresh_signal(acknowledged_exit, terminal):
    engine, broker, market = acknowledged_exit
    broker.history = (history(status=terminal, filled_quantity=0, average_fill_price=0),)
    assert isinstance(sell_check(engine, quantity=2), PendingOrderCheck)
    assert not engine.automatic_order_guard.session_store.load_sell_receipts()
    engine.run_once()
    assert [(row.side, row.qty) for row in broker.orders] == [("sell", 2), ("sell", 2)]


@pytest.mark.parametrize("filled", [1, 2])
def test_terminal_fill_requires_matching_change_in_held_quantity(acknowledged_exit, filled):
    engine, broker, market = acknowledged_exit
    broker.history = (history(status="filled" if filled == 2 else "canceled", filled_quantity=filled),)
    store = engine.automatic_order_guard.session_store
    assert not isinstance(sell_check(engine), PendingOrderCheck)
    assert store.load_sell_receipts()
    if filled == 2:
        del market.positions["AAPL"]
        block = sell_check(engine)
        assert block.reason == "automatic_sell_position_changed"
    else:
        market.positions["AAPL"] = Position("AAPL", 1, 239, 300)
        assert isinstance(sell_check(engine), PendingOrderCheck)
    assert not store.load_sell_receipts()


def test_unrelated_position_can_exit_while_another_sell_unresolved(acknowledged_exit):
    engine, broker, market = acknowledged_exit
    market.positions["MSFT"] = Position("MSFT", 1, 239, 300)
    assert isinstance(sell_check(engine, "MSFT"), PendingOrderCheck)
    assert engine.automatic_order_guard.session_store.load_sell_receipts()


def test_repeated_waiting_signal_preserves_order_allowance(acknowledged_exit):
    engine, broker, market = acknowledged_exit
    guard = engine.automatic_order_guard
    before = guard.session_store.load_safety_state().sell_count, guard.authorization_attempts
    for _ in range(2):
        engine.run_once()
        market.now += timedelta(minutes=5)
    assert len(broker.orders) == 1
    assert (guard.session_store.load_safety_state().sell_count, guard.authorization_attempts) == before


def test_sell_submission_and_decision_both_retain_acknowledged_id(acknowledged_exit):
    engine, _, _ = acknowledged_exit
    audit = engine.automatic_order_guard.audit
    ack = next(e for e in audit.events if e.event_type == "automatic_order_submitted")
    assert ack.payload["broker_order_id"] == "0000000001"
    assert ack.payload["account_digest"]
    path = engine.strategy_artifact_paths.audit_log_path
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    decision = next(e["payload"] for e in events if e["event_type"] == "operational_decision"
                    and e["payload"]["action"] == "sell")
    assert decision["broker_order_id"] == ack.payload["broker_order_id"]
    assert "executed_at" not in decision


def test_accepted_response_without_order_id_is_uncertain_after_restart(tmp_path):
    market, broker = SellMarket(), LaggingBroker()
    def without_id(order):
        broker.orders.append(order)
        return {"rt_cd": "0", "output": {"ODNO": ""}}
    broker.submit_order = without_id
    engine = make_engine(tmp_path, broker, market)
    engine.run_once()
    assert len(broker.orders) == 1
    claims = json.loads(engine.automatic_order_guard.session_store.path.read_text(encoding="utf-8"))["claims"]
    assert [record["status"] for record in claims.values()] == ["uncertain"]

    market.now += timedelta(minutes=10)
    restarted = make_engine(tmp_path, broker, market)
    restarted._clock = lambda: market.now
    restarted.run_once()
    assert len(broker.orders) == 1


@pytest.mark.parametrize("interruption", ["timeout", "process_exit"])
def test_prepared_sell_survives_unacknowledged_transport_and_protects_other_position(tmp_path, interruption):
    market, broker = SellMarket(), LaggingBroker()
    engine = make_engine(tmp_path, broker, market)
    path = engine.automatic_order_guard.session_store.path
    normal_submit = broker.submit_order

    def interrupt(order):
        disk = TradingSessionStore(path)
        [(_, pending)] = disk.load_sell_receipts()
        assert pending.symbol == order.symbol and pending.planned_quantity == order.qty
        assert pending.initial_position_qty == 2 and pending.order_id == "" and pending.account_digest
        broker.orders.append(order)
        if interruption == "timeout":
            raise TimeoutError("broker response unobserved")
        raise SystemExit("worker interrupted after sending")

    broker.submit_order = interrupt
    if interruption == "timeout":
        engine.run_once()
    else:
        with pytest.raises(SystemExit):
            engine.run_once()
    assert len(broker.orders) == 1

    broker.submit_order = normal_submit
    market.now += timedelta(minutes=10)
    restarted = make_engine(tmp_path, broker, market)
    restarted._clock = lambda: market.now
    restarted.run_once()
    assert len(broker.orders) == 1 and TradingSessionStore(path).load_sell_receipts()

    market.now += timedelta(minutes=10)
    market.positions = {"MSFT": Position("MSFT", 1, 239, 300)}
    restarted.run_once()
    assert [(row.symbol, row.side) for row in broker.orders] == [("AAPL", "sell"), ("MSFT", "sell")]


def test_definitive_rejection_releases_reservation_for_next_signal(tmp_path):
    market, broker = SellMarket(), LaggingBroker()
    engine = make_engine(tmp_path, broker, market)
    engine._clock = lambda: market.now
    normal_submit = broker.submit_order
    def reject(order):
        broker.orders.append(order)
        raise BrokerOrderRejected("test_rejection")
    broker.submit_order = reject
    engine.run_once()
    assert len(broker.orders) == 1
    assert not engine.automatic_order_guard.session_store.load_sell_receipts()
    market.now += timedelta(minutes=10)
    broker.submit_order = normal_submit
    engine.run_once()
    assert [(row.symbol, row.side) for row in broker.orders] == [("AAPL", "sell"), ("AAPL", "sell")]


def test_another_accounts_matching_order_history_cannot_release_receipt(acknowledged_exit):
    engine, broker, market = acknowledged_exit
    store = engine.automatic_order_guard.session_store
    [(digest, accepted)] = store.load_sell_receipts()
    foreign = "b" * 64
    assert accepted.account_digest != foreign
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["claims"][digest]["sell_receipt"]["account_digest"] = foreign
    store.path.write_text(json.dumps(data), encoding="utf-8")
    broker.history = (history(status="canceled", filled_quantity=1),)
    market.positions["AAPL"] = Position("AAPL", 1, 239, 300)
    assert not isinstance(sell_check(engine), PendingOrderCheck)
    assert store.load_sell_receipts()


def test_production_store_rejects_a_receipt_for_another_account(acknowledged_exit, tmp_path):
    from nasdaq_auto_trader.production_ownership import ProductionSessionStore
    from nasdaq_auto_trader.trading_session_store import SessionStoreError
    engine, _, _ = acknowledged_exit
    [(_, accepted)] = engine.automatic_order_guard.session_store.load_sell_receipts()
    store = ProductionSessionStore(tmp_path / "production-session.json", "a"*64)
    key = SignalKey("2026-07-13", "auto", "v1", "AAPL", "sell", "test")
    assert store.claim(key).granted
    with pytest.raises(SessionStoreError):
        store.complete(key, ClaimStatus.SUBMITTED, sell_receipt=replace(accepted, account_digest="b"*64))
    assert not store.load_sell_receipts()
    assert store.lookup_claim(key).status is ClaimStatus.SUBMITTING
    store.complete(key, ClaimStatus.SUBMITTED, sell_receipt=replace(accepted, account_digest="a"*64))
    [(digest, saved)] = store.load_sell_receipts()
    assert digest == key.digest() and saved.account_digest == "a"*64


def test_pre_upgrade_store_preserves_existing_claims_and_buy_receipts(tmp_path):
    path = tmp_path / "legacy-session.json"
    store = TradingSessionStore(path)
    buy = SignalKey("2026-07-13", "auto", "v1", "XYZ", "buy", "t0")
    old_sell = replace(buy, side="sell", symbol="ABC")
    assert store.claim(buy).granted and store.claim(old_sell).granted
    receipt = AcceptedBuyReceipt("77", "XYZ", buy.market_date, 0, 3)
    store.complete(buy, ClaimStatus.SUBMITTED, receipt)
    store.complete(old_sell, ClaimStatus.SUBMITTED)
    raw = json.loads(path.read_text(encoding="utf-8"))
    for row in raw["claims"].values():
        row.pop("sell_receipt", None)
    path.write_text(json.dumps(raw), encoding="utf-8")

    reopened = TradingSessionStore(path)
    assert reopened.load_buy_receipts() == ((buy.digest(), receipt),)
    assert not reopened.load_sell_receipts()
    assert reopened.lookup_claim(old_sell).status is ClaimStatus.SUBMITTED
