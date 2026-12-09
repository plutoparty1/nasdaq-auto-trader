"""Offline reproduction of the cash-constrained renewal and partial read outage."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.models import AccountSnapshot, Position
from nasdaq_auto_trader.pocket_live import LiveWebService
from tests.test_release_lifecycle import ReleaseLifecycleTests as LifecycleFixture


@pytest.fixture
def scenario():
    test = LifecycleFixture("test_opening_real_service_does_not_create_trading_authority")
    test.setUp()
    try: yield test
    finally: test.doCleanups()


def test_expired_real_period_reloads_after_restart_and_renews_only_with_explicit_review(scenario):
    web = scenario.web
    now = datetime.now(UTC)
    expired = now - timedelta(hours=5)
    web.store.begin_period(web.account_id, {
        "started_at": (expired - timedelta(days=30)).isoformat(),
        "expires_at": expired.isoformat(), "consent_id": "expired-consent",
    }, 62.8)
    web.schedule.revoke()
    scenario.client.get_account = lambda **kw: AccountSnapshot(16.12, 134.7024, 16.12)
    scenario.client.list_positions = lambda **kw: {"HELD": Position("HELD", 3, 30, 10)}
    with patch("nasdaq_auto_trader.production_checks._readonly_portfolio_counts", return_value=(1, 0, 0, 0)):
        restarted = LiveWebService(scenario.root/"reopened", scenario.app, scenario.broker)
        try:
            state = restarted.refresh()
            assert not restarted.schedule.read()
            assert restarted.store.period_id == "expired-consent"
            assert "pocket_period_expired" in state["blocker_codes"]
            assert state["automatic"]["expired_at"] == expired.isoformat()
            assert state["account_budget"]["new_buy_capacity_below_minimum"] is True
            assert not state["on"] and not state["automatic"]["enabled"]
            with restarted.store.db() as db:
                assert db.execute("SELECT count(*) FROM periods").fetchone()[0] == 1
                assert db.execute("SELECT count(*) FROM halts WHERE period='period'").fetchone()[0] == 0
            review = restarted.prepare_on()
            assert review["can_confirm"] and not restarted.schedule.read()
            assert review["effective_limits"]["entry_blockers"] == ["budget_cannot_afford_minimum_share"]
            with pytest.raises(ValueError):
                restarted.turn_on(review["review_digest"], False)
            renewed = restarted.turn_on(review["review_digest"], True)
            assert renewed["automatic"]["enabled"] and not renewed["on"]
            assert not renewed["automatic"].get("expired_at")
            assert restarted.store.period_id != "expired-consent"
            with restarted.store.db() as db:
                assert db.execute("SELECT count(*) FROM periods").fetchone()[0] == 2
        finally:
            restarted.service.shutdown()


def test_rolling_fill_failure_is_explicitly_stale_and_does_not_hide_fresh_balance(scenario):
    web, reader = scenario.web, scenario.client
    prior = SimpleNamespace(submitted_at=datetime.now(UTC), symbol="HELD", side="buy", filled_quantity=1,
                            average_fill_price=10, status="filled", is_original_order=True)
    reader.list_order_history = lambda *a: (prior,)
    first = web.refresh()
    assert not first["trade_history"]["stale"] and first["trades"][0]["symbol"] == "HELD"
    reader.get_account = lambda **kw: AccountSnapshot(16.12, 134.7024, 16.12)
    def offline(*a, **kw): raise BrokerRequestError("simulated read outage")
    reader.list_order_history = offline
    second = web.refresh()
    assert not second["error"] and second["cash_usd"] == 16.12
    assert second["trades"] == first["trades"] and second["trade_history"]["stale"]
    assert second["trade_history"]["checked_at"] == first["trade_history"]["checked_at"]
    assert second["health"]["jobs"]["trade_history_refresh"]["status"] == "retry_wait"
    reader.list_order_history = lambda *a: ()
    third = web.refresh()
    assert not third["trade_history"]["stale"] and not third["trades"]
    reader.list_open_orders = offline
    assert web.refresh()["error"]
