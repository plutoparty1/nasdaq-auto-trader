import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from nasdaq_auto_trader.broker_failure_policy import is_recoverable_entry_rejection
from nasdaq_auto_trader.brokers.common import BrokerOrderRejected, BrokerRequestError
from nasdaq_auto_trader.order_rejection_guard import CONSECUTIVE_LIMIT, OrderRejectionGuard
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_schedule import RecurringOperation

NOW = datetime(2026, 12, 24, 14, 30, tzinfo=UTC)


def arm(path):
    path.write_text(json.dumps({
        "enabled": True,
        "started_at": (NOW - timedelta(days=1)).isoformat(),
        "expires_at": (NOW + timedelta(days=10)).isoformat(),
        "consent": "user_confirmed_recurring_regular_sessions_v1",
        "binding": {"a": 1},
    }), encoding="utf-8")


def make_web(tmp_path):
    web = LiveWebService(tmp_path)
    events = []
    controller = SimpleNamespace(
        state="running",
        is_due=lambda: True,
        run_operating_cycle=lambda: (_ for _ in ()).throw(web._pending_error),
        resume=lambda: events.append("resume") or setattr(controller, "state", "running"),
        last_results=[],
    )
    web.service = SimpleNamespace(
        controller=controller,
        status=lambda: {"status": "running", "submission_enabled": True},
        shutdown=lambda: events.append("shutdown") or setattr(controller, "state", "stopped"),
        gate=SimpleNamespace(
            set_submission_enabled=lambda value: events.append(("gate", value)),
            set_entries_enabled=lambda value: events.append(("entries", value)),
        ),
        runtime=SimpleNamespace(session_path=tmp_path / "trading_session.json"),
        _current_binding=lambda: SimpleNamespace(),
    )
    web.schedule = RecurringOperation(tmp_path / "consent.json", web.service, clock=lambda: NOW)
    arm(tmp_path / "consent.json")
    web.positions = [
        {"symbol": "APXT", "qty": 1, "entry": 1.0, "value": 1.0, "pnl": 0.0},
        {"symbol": "BMBL", "qty": 1, "entry": 1.0, "value": 1.0, "pnl": 0.0},
        {"symbol": "CCC", "qty": 1, "entry": 1.0, "value": 1.0, "pnl": 0.0},
    ]
    web.schedule.tick = lambda *args: None
    return web, events, controller


def rejection_error():
    return BrokerOrderRejected("APBK0918", diagnostics={
        "rt_cd": "1", "msg_cd": "APBK0918", "msg1": "주문가능금액이 부족합니다",
        "http_status": 200, "endpoint": "/uapi/overseas-stock/v1/trading/order",
        "method": "POST", "symbol": "SPYM", "exchange": "AMEX", "side": "buy",
    })


def test_apbk1672_keeps_consent_and_does_not_raise_operating_error(tmp_path):
    web, events, controller = make_web(tmp_path)
    controller.state = "paused"
    web._pending_error = BrokerOrderRejected("APBK1672", diagnostics={
        "rt_cd": "7", "msg_cd": "APBK1672",
        "msg1": "해외ETP 거래 미신청계좌는 해외ETP 거래가 불가합니다",
        "http_status": 200, "endpoint": "/uapi/overseas-stock/v1/trading/order",
        "method": "POST", "symbol": "SPYM", "exchange": "AMEX", "side": "buy",
    })
    web.tick()
    consent = json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))
    assert consent["enabled"] is True
    assert "shutdown" not in events
    assert "resume" in events
    assert controller.state == "running"
    assert web.schedule.status()["enabled"] is True
    assert "APBK1672" in web.error
    starts = tmp_path / "recurring-starts.jsonl"
    if starts.exists():
        assert "operating_error" not in starts.read_text(encoding="utf-8")


def test_apbk1672_generic_request_error_is_recoverable_entry_rejection(tmp_path):
    error = BrokerRequestError("KIS API error", diagnostics={
        "rt_cd": "7", "msg_cd": "APBK1672",
        "msg1": "해외ETP 거래 미신청계좌는 해외ETP 거래가 불가합니다",
        "http_status": 200, "endpoint": "/uapi/overseas-stock/v1/trading/order",
        "method": "POST", "symbol": "SPYM", "exchange": "AMEX", "side": "buy",
    })
    assert is_recoverable_entry_rejection(error) is True
    web, events, controller = make_web(tmp_path)
    controller.state = "paused"
    web._pending_error = error
    web.tick()
    consent = json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))
    assert consent["enabled"] is True
    assert "shutdown" not in events
    starts = tmp_path / "recurring-starts.jsonl"
    if starts.exists():
        assert "operating_error" not in starts.read_text(encoding="utf-8")


def test_recoverable_entry_rejection_keeps_consent_and_holding_monitor(tmp_path):
    web, events, controller = make_web(tmp_path)
    controller.state = "paused"
    web._pending_error = rejection_error()
    web.tick()
    consent = json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))
    assert consent["enabled"] is True
    assert "shutdown" not in events
    assert "resume" in events
    assert controller.state == "running"
    assert web.schedule.status()["enabled"] is True
    assert "APBK0918" in web.error
    assert web.last_broker_rejection["msg_cd"] == "APBK0918"
    assert web.last_broker_rejection["symbol"] == "SPYM"
    health = json.loads((tmp_path / "operational-errors.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert health["broker"]["msg1"] == "주문가능금액이 부족합니다"


def test_auth_failure_still_revokes_recurring_consent(tmp_path):
    web, events, controller = make_web(tmp_path)
    web._pending_error = BrokerRequestError("KIS API error", diagnostics={
        "rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token 입니다",
        "http_status": 200, "endpoint": "/uapi/overseas-stock/v1/trading/order",
        "method": "POST", "symbol": "SPYM", "side": "buy",
    })
    web.tick()
    consent = json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))
    assert consent["enabled"] is False
    assert "shutdown" in events
    audit = (tmp_path / "recurring-starts.jsonl").read_text(encoding="utf-8")
    assert "operating_error" in audit
    assert controller.state == "stopped"


def test_timeout_still_revokes_because_order_outcome_is_unknown(tmp_path):
    web, events, _ = make_web(tmp_path)
    web._pending_error = BrokerRequestError("response lost after submission")
    assert is_recoverable_entry_rejection(web._pending_error) is False
    web.tick()
    assert json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))["enabled"] is False
    assert "shutdown" in events


def test_per_symbol_cooldown_and_consecutive_limit_block_buy_retries(tmp_path):
    guard = OrderRejectionGuard(tmp_path / "order-rejection-guard.json")
    assert guard.buy_block_reason("SPYM", NOW) == ""
    guard.record_buy_rejection("SPYM", NOW, {"msg_cd": "APBK1672", "msg1": "rejected", "symbol": "SPYM"})
    assert guard.buy_block_reason("SPYM", NOW + timedelta(minutes=1)) == "broker_rejection_cooldown"
    assert guard.buy_block_reason("QQQM", NOW + timedelta(minutes=1)) == ""
    guard.record_buy_rejection("QQQM", NOW + timedelta(minutes=2), {"msg_cd": "APBK0918"})
    guard.record_buy_rejection("SPLG", NOW + timedelta(minutes=3), {"msg_cd": "APBK0918"})
    assert guard.snapshot()["consecutive"] == CONSECUTIVE_LIMIT
    assert guard.buy_block_reason("IVV", NOW + timedelta(minutes=4)) == "broker_rejection_circuit_open"
    restarted = OrderRejectionGuard(tmp_path / "order-rejection-guard.json")
    assert restarted.buy_block_reason("SPYM", NOW + timedelta(minutes=5)) == "broker_rejection_circuit_open"
