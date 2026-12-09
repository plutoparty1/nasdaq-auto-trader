"""Phase 1: evidence-only alert when positions are held but no recurring session watches them.

None of these tests (or the code under test) places, cancels or changes an order.
"""
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import nasdaq_auto_trader.pocket_schedule as schedule_module
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_schedule import RecurringOperation, idle_unmonitored

OPEN = datetime(2026, 11, 12, 15, 0, tzinfo=UTC)  # Thu 10:00 New York, regular session
MARK = "user_confirmed_recurring_regular_sessions_v1"


class Clock:
    def __init__(self, now=OPEN):
        self.now = now

    def __call__(self):
        return self.now


class ForbiddenService:
    """Any use of the trading service by the monitor is a test failure."""

    def __getattr__(self, name):
        raise AssertionError(f"monitor touched service.{name}")


@pytest.fixture(autouse=True)
def session_open(monkeypatch):
    state = {"open": True}
    monkeypatch.setattr(schedule_module, "regular_market_session", lambda now=None: SimpleNamespace(is_open=state["open"]))
    return state


def arm_file(path, now=OPEN, days=10):
    path.write_text(json.dumps({"enabled": True, "started_at": (now - timedelta(days=1)).isoformat(),
        "expires_at": (now + timedelta(days=days)).isoformat(), "consent_id": "c1", "period_id": "p1",
        "binding": {"x": 1}, "consent": MARK}), encoding="utf-8")


def audit(path):
    file = path.with_name("recurring-starts.jsonl")
    return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()] if file.exists() else []


def make(tmp_path, clock=None, service=None):
    path = tmp_path / "consent.json"
    return path, RecurringOperation(path, service or ForbiddenService(), clock=clock or Clock())


# ---- why read() is empty -------------------------------------------------

@pytest.mark.parametrize("text,reason", [
    (None, "consent_missing"),
    ("not json{", "consent_invalid"),
    ("[1, 2]", "consent_invalid"),
    ('{"enabled": false}', "consent_disabled"),
    (json.dumps({"enabled": True, "consent": "other"}), "consent_invalid"),
    (json.dumps({"enabled": True, "consent": MARK, "started_at": "2026-11-12T00:00:00", "expires_at": "2026-11-13T00:00:00"}),
     "consent_period_invalid"),
    (json.dumps({"enabled": True, "consent": MARK, "started_at": "2026-11-01T00:00:00+00:00",
                 "expires_at": "2026-12-30T00:00:00+00:00"}), "consent_period_invalid"),
    (json.dumps({"enabled": True, "consent": MARK}), "consent_invalid"),
])
def test_inspect_explains_every_empty_read(tmp_path, text, reason):
    path, op = make(tmp_path)
    if text is not None:
        path.write_text(text, encoding="utf-8")
    value, why = op.inspect()
    assert (value, why) == ({}, reason)
    assert op.read() == {} and op.last_read_reason == reason


def test_unreadable_consent_is_reported_not_silent(tmp_path):
    path, op = make(tmp_path)
    path.mkdir()  # a directory cannot be read as a file
    assert op.inspect() == ({}, "consent_unreadable")
    path.rmdir()
    path.write_bytes(b"\xff\xfe\x00bad")
    assert op.inspect()[1] in {"consent_invalid", "consent_unreadable"}


def test_valid_consent_unchanged_by_inspection(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    before = path.read_bytes()
    value = op.read()
    assert value["consent_id"] == "c1" and op.last_read_reason == ""
    assert path.read_bytes() == before


# ---- revoke evidence -----------------------------------------------------

def test_revoke_keeps_consent_semantics_and_logs_reason_once(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    op.revoke("binding_changed")
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False}
    assert op.read() == {} and op.last_read_reason == "consent_disabled"
    records = audit(path)
    assert [(r["status"], r["reason"]) for r in records] == [("consent_revoked", "binding_changed")]
    op.revoke("user_turned_off")  # already revoked: no new evidence line
    assert len(audit(path)) == 1


def test_unknown_revoke_reason_is_normalised_and_default_is_backward_compatible(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    op.revoke("some free text with account 123")
    assert audit(path)[0]["reason"] == "unspecified"
    assert "123" not in path.with_name("recurring-starts.jsonl").read_text(encoding="utf-8")
    arm_file(path)
    op.revoke()
    assert audit(path)[-1]["reason"] == "unspecified"


# ---- unmonitored positions ----------------------------------------------

def test_revoked_consent_with_positions_is_reported_with_revoke_reason(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    op.revoke("binding_changed")
    state = op.observe_unmonitored(["AGNC", "ANGO", "AGNC"], running=False)
    assert state["active"] and state["symbols"] == ["AGNC", "ANGO"]
    assert state["reason"] == "binding_changed" and state["consent_state"] == "consent_disabled"
    assert op.status()["unmonitored_positions"]["reason"] == "binding_changed"
    lines = [r for r in audit(path) if r["status"] == "unmonitored_positions"]
    assert len(lines) == 1
    assert lines[0]["reason"] == "binding_changed" and lines[0]["symbols"] == ["AGNC", "ANGO"]


def test_reason_survives_process_restart_via_audit_trail(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    op.revoke("operating_error")
    restarted = RecurringOperation(path, ForbiddenService(), clock=Clock())
    assert restarted.observe_unmonitored(["CCC"], running=False)["reason"] == "operating_error"
    # not logged again by the restarted process on the same market date
    assert len([r for r in audit(path) if r["status"] == "unmonitored_positions"]) == 1


def test_rate_limited_once_per_market_date_and_reason(tmp_path):
    clock = Clock()
    path, op = make(tmp_path, clock)
    arm_file(path)
    op.revoke("binding_changed")
    for minute in range(30):
        clock.now = OPEN + timedelta(minutes=minute)
        op.observe_unmonitored(["AGNC"], running=False)
    assert len([r for r in audit(path) if r["status"] == "unmonitored_positions"]) == 1
    clock.now = OPEN + timedelta(days=1)
    op.observe_unmonitored(["AGNC"], running=False)
    clock.now = OPEN + timedelta(days=1, minutes=1)
    op.observe_unmonitored(["AGNC"], running=False)
    assert len([r for r in audit(path) if r["status"] == "unmonitored_positions"]) == 2


@pytest.mark.parametrize("symbols,running,is_open", [([], False, True), (["AGNC"], True, True), (["AGNC"], False, False)])
def test_no_alert_when_flat_running_or_market_closed(tmp_path, session_open, symbols, running, is_open):
    session_open["open"] = is_open
    path, op = make(tmp_path)
    assert op.observe_unmonitored(symbols, running=running) == idle_unmonitored()
    assert audit(path) == []


def test_missing_consent_with_positions_is_definite(tmp_path):
    path, op = make(tmp_path)
    state = op.observe_unmonitored(["APXT"], running=False)
    assert state["active"] and state["reason"] == "consent_missing"


def test_expired_consent_reported(tmp_path):
    clock = Clock()
    path, op = make(tmp_path, clock)
    arm_file(path, days=1)
    clock.now = OPEN + timedelta(days=2)
    assert op.observe_unmonitored(["APXT"], running=False)["reason"] == "consent_expired"


def test_valid_consent_not_running_waits_out_grace_then_reports(tmp_path):
    clock = Clock()
    path, op = make(tmp_path, clock)
    arm_file(path)
    assert not op.observe_unmonitored(["APXT"], running=False)["active"]
    clock.now = OPEN + timedelta(minutes=4)
    assert not op.observe_unmonitored(["APXT"], running=False)["active"]
    clock.now = OPEN + timedelta(minutes=5)
    state = op.observe_unmonitored(["APXT"], running=False)
    assert state["active"] and state["reason"] == "session_not_running" and state["consent_state"] == "valid"
    assert audit(path)[-1]["status"] == "unmonitored_positions"
    # monitoring resumes -> cleared
    assert op.observe_unmonitored(["APXT"], running=True) == idle_unmonitored()


def test_start_blockers_reported_as_coded_values_only(tmp_path):
    clock = Clock()
    path, op = make(tmp_path, clock)
    arm_file(path)
    op.blockers = ["preflight_review_changed", "private broker text account 12345678"]
    op.observe_unmonitored(["APXT"], running=False)
    clock.now = OPEN + timedelta(minutes=6)
    state = op.observe_unmonitored(["APXT"], running=False)
    assert state["reason"] == "start_blocked"
    assert state["blockers"] == ["preflight_review_changed", "unclassified_start_blocker"]
    assert "12345678" not in path.with_name("recurring-starts.jsonl").read_text(encoding="utf-8")


def test_observer_is_evidence_only_and_never_raises(tmp_path, monkeypatch):
    path, op = make(tmp_path)
    arm_file(path)
    before = path.read_bytes()
    op.observe_unmonitored(["APXT"], running=False)
    assert path.read_bytes() == before  # consent untouched; service (ForbiddenService) untouched
    monkeypatch.setattr(schedule_module, "regular_market_session", lambda now=None: 1 / 0)
    assert op.observe_unmonitored(["APXT"], running=False) is not None  # swallowed


def test_unwritable_audit_does_not_break_observation(tmp_path):
    path, op = make(tmp_path)
    arm_file(path)
    op.revoke("binding_changed")
    path.with_name("recurring-starts.jsonl").unlink()
    path.with_name("recurring-starts.jsonl").mkdir()  # appends now fail with OSError
    state = op.observe_unmonitored(["AGNC"], running=False)
    assert state["active"] and state["reason"] == "binding_changed"


# ---- tick(): previously silent paths now leave evidence ------------------

class TickService:
    def __init__(self, binding):
        self.binding = binding
        self.calls = []
        self.controller = SimpleNamespace(state="stopped")

    def _current_binding(self):
        return _Binding(**self.binding)

    def shutdown(self):
        self.calls.append("shutdown")

    def prepare_start(self):
        raise AssertionError("tick must not start a session in these tests")


@dataclass
class _Binding:
    a: int = 1


def test_tick_binding_change_records_reason_and_still_revokes(tmp_path):
    path = tmp_path / "consent.json"
    service = TickService({"a": 2})
    op = RecurringOperation(path, service, clock=Clock())
    arm_file(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    value["binding"] = {"a": 1}
    path.write_text(json.dumps(value), encoding="utf-8")
    op.tick(lambda: False, lambda: "")
    assert op.status()["enabled"] is False
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False}
    assert [(r["status"], r["reason"]) for r in audit(path)] == [("consent_revoked", "binding_changed")]


def test_tick_logs_corrupt_consent_once_per_market_date(tmp_path):
    path = tmp_path / "consent.json"
    op = RecurringOperation(path, TickService({}), clock=Clock())
    path.write_text("{corrupt", encoding="utf-8")
    for _ in range(5):
        op.tick(lambda: False, lambda: "")
    assert [(r["status"], r["reason"]) for r in audit(path)] == [("consent_unavailable", "consent_invalid")]


def test_tick_does_not_log_for_never_armed_or_user_off(tmp_path):
    path = tmp_path / "consent.json"
    op = RecurringOperation(path, TickService({}), clock=Clock())
    op.tick(lambda: False, lambda: "")
    path.write_text('{"enabled": false}', encoding="utf-8")
    op.tick(lambda: False, lambda: "")
    assert audit(path) == []


# ---- LiveWebService wiring / API state -----------------------------------

def make_web(tmp_path, consent=True, positions=(("AGNC", 3.0), ("ANGO", 2.0))):
    web = LiveWebService(tmp_path)
    orders = []
    controller = SimpleNamespace(state="stopped", is_due=lambda: False,
                                 run_operating_cycle=lambda: orders.append("cycle"))
    web.service = SimpleNamespace(controller=controller, status=lambda: {}, shutdown=lambda: orders.append("shutdown"),
                                  gate=SimpleNamespace(set_submission_enabled=lambda v: orders.append(("gate", v))),
                                  _current_binding=lambda: _Binding(a=1))
    web.schedule = RecurringOperation(tmp_path / "consent.json", web.service, clock=Clock())
    if consent:
        arm_file(tmp_path / "consent.json")
        value = json.loads((tmp_path / "consent.json").read_text(encoding="utf-8"))
        value["binding"] = {"a": 1}
        (tmp_path / "consent.json").write_text(json.dumps(value), encoding="utf-8")
    web.positions = [{"symbol": s, "qty": q, "entry": 1.0, "value": 1.0, "pnl": 0.0} for s, q in positions]
    return web, orders


def test_web_tick_reports_after_consent_revoked_without_any_order_activity(tmp_path):
    web, orders = make_web(tmp_path)
    web.schedule.revoke("binding_changed")
    web.tick()
    unmonitored = web.schedule.status()["unmonitored_positions"]
    assert unmonitored["active"] and unmonitored["symbols"] == ["AGNC", "ANGO"] and unmonitored["reason"] == "binding_changed"
    assert orders == []  # no cycle, no shutdown, no gate change, nothing submitted


def test_web_tick_ignores_zero_quantity_positions(tmp_path):
    web, _ = make_web(tmp_path, positions=(("AGNC", 0.0),))
    web.schedule.revoke("binding_changed")
    web.tick()
    assert web.schedule.status()["unmonitored_positions"] == idle_unmonitored()


def test_status_contains_idle_shape_by_default(tmp_path):
    _, op = make(tmp_path)
    assert op.status()["unmonitored_positions"] == idle_unmonitored()


def test_observer_failure_never_becomes_a_trading_error_or_revokes_consent(tmp_path):
    web, orders = make_web(tmp_path)
    revoked = []
    web.schedule.revoke = lambda *a, **k: revoked.append(a)

    def boom(*a, **k):
        raise RuntimeError("monitor bug")

    web.schedule.tick = lambda *a: None  # isolate the observer from the start logic
    web.schedule.observe_unmonitored = boom
    web.tick()
    assert revoked == [] and orders == []
    web.schedule = SimpleNamespace(tick=lambda *a: None, revoke=lambda *a: revoked.append(a))  # stub without observer
    web.tick()
    assert revoked == [] and orders == []
