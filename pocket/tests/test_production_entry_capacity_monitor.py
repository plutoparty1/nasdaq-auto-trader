from dataclasses import replace
from datetime import UTC, datetime
import json
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import production_checks, production_service
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest
from nasdaq_auto_trader.pocket_policy import PocketSettings
from tests.test_cash_only_approved_runtime import approved_runtime
from tests.test_production_service import service


LOW_CASH = "budget_cannot_afford_minimum_share"
MARKET_OPEN = datetime(2026, 11, 17, 15, tzinfo=UTC)


@pytest.fixture
def preflight_state(approved_runtime, monkeypatch):
    from nasdaq_auto_trader.production_sizing import candidate_runtime

    runtime, resolved = approved_runtime
    (runtime.app_dir / "pocket-policy.json").write_text(
        json.dumps(PocketSettings().trading_terms()), encoding="utf-8")
    inputs = SimpleNamespace(account=AccountSnapshot(16.12, 134.7024, 16.12),
                             portfolio=(5, 0, 0, 0))
    monkeypatch.setattr(production_checks, "resolve_strategy", lambda *args: resolved)
    monkeypatch.setattr(production_checks, "load_default_universe", lambda: None)
    monkeypatch.setattr(production_checks, "universe_freshness",
                        lambda *args: SimpleNamespace(blocked_reason=""))
    monkeypatch.setattr(production_checks, "regular_market_session",
                        lambda *args: SimpleNamespace(is_open=True))
    monkeypatch.setattr(production_checks, "conflicting_processes", lambda *args: [])
    monkeypatch.setattr(production_checks, "_readonly_portfolio_counts",
                        lambda *args: inputs.portfolio)
    monkeypatch.setattr(production_checks, "fee_confirmed", lambda *args: True)

    def readonly_client(runtime, *, read_only):
        assert read_only is True
        return SimpleNamespace(get_account=lambda *, refresh: inputs.account)

    monkeypatch.setattr(production_checks, "make_client", readonly_client)
    return candidate_runtime(runtime), inputs


@pytest.mark.parametrize("cash", [16.12, 0])
def test_owned_cash_only_book_can_request_protection_review_without_buy_cash(preflight_state, cash):
    runtime, inputs = preflight_state
    inputs.account = AccountSnapshot(cash, 134.7024, cash)
    review = production_checks.preflight(runtime, MARKET_OPEN)
    assert review["status"] == "ready_for_explicit_approval", review["blockers"]
    assert review["blockers"] == []
    assert review["entry_blockers"] == review["effective_limits"]["entry_blockers"] == [LOW_CASH]
    assert review["position_count"] == 5
    assert review["approval_issued"] is False and review["submitted_order"] is False


@pytest.mark.parametrize(("open_orders", "expected_ceiling"), [(0, 3.0575), (1, 0)])
def test_review_shows_current_fee_inclusive_cash_ceiling(preflight_state, open_orders, expected_ceiling):
    runtime, inputs = preflight_state
    runtime = replace(runtime, config=replace(runtime.config, risk=replace(runtime.config.risk, min_cash_buffer_pct=.10)))
    inputs.account = AccountSnapshot(16.32, 132.625, 16.32)
    inputs.portfolio = (5, open_orders, 0, 0)
    review = production_checks.preflight(runtime, MARKET_OPEN)
    effective = review["effective_limits"]
    assert "reference_20_61_one_share_allowed" not in effective
    assert effective["reference_single_position_limit"] > 20.61
    budget = effective["account_cash_entry_budget"]
    assert budget["cash_usd"] == budget["spendable_cash_usd"] == 16.32
    assert budget["cash_buffer_usd"] == pytest.approx(13.2625)
    assert budget["max_entry_including_fee_usd"] == pytest.approx(expected_ceiling)
    assert budget["pending_orders_block_new_buys"] is bool(open_orders)
    assert budget["minimum_entry_price_usd"] == 5
    assert review["approval_issued"] is False and review["submitted_order"] is False


def test_funding_fluctuation_does_not_invalidate_review_digest(preflight_state):
    runtime, inputs = preflight_state
    first = production_checks.preflight(runtime, MARKET_OPEN)
    inputs.account = AccountSnapshot(50, 134.7024, 50)
    second = production_checks.preflight(runtime, MARKET_OPEN)
    assert first["entry_blockers"] == [LOW_CASH]
    assert second["entry_blockers"] == []
    assert first["binding"] == second["binding"]
    assert first["review_digest"] == second["review_digest"]


@pytest.mark.parametrize("portfolio,blocker", [
    ((0, 0, 0, 0), LOW_CASH),
    ((5, 0, 1, 0), "existing_positions_require_separate_management_review"),
    ((5, 1, 0, 1), "existing_open_orders_require_reconciliation"),
])
def test_empty_or_unreconciled_book_keeps_global_funding_and_ownership_guards(
        preflight_state, portfolio, blocker):
    runtime, inputs = preflight_state
    inputs.portfolio = portfolio
    inputs.account = AccountSnapshot(0, 134.7024, 0)
    review = production_checks.preflight(runtime, MARKET_OPEN)
    assert review["status"] == "blocked"
    assert blocker in review["blockers"]
    assert "account_funding_required" in review["blockers"]
    assert review["entry_blockers"] == []


def test_legacy_low_cash_book_keeps_global_minimum_share_requirement(preflight_state):
    runtime, _ = preflight_state
    legacy = replace(runtime, config=replace(runtime.config, risk=replace(runtime.config.risk,
        cash_only_portfolio=False, max_total_exposure_pct=.30)))
    review = production_checks.preflight(legacy, MARKET_OPEN)
    assert review["status"] == "blocked"
    assert LOW_CASH in review["blockers"]
    assert not review["entry_blockers"]


@pytest.mark.parametrize("cash,equity,power", [
    (-1, 130, 0), (0, 0, 0), (0, float("nan"), 0), (1, 130, -1), (25, 10, 25),
])
def test_invalid_or_unfunded_account_still_blocks_all_start_modes(preflight_state, cash, equity, power):
    runtime, inputs = preflight_state
    inputs.account = AccountSnapshot(cash, equity, power)
    review = production_checks.preflight(runtime, MARKET_OPEN)
    assert review["status"] == "blocked"
    assert {"account_funding_required", "kis_readonly_account_unavailable"} & set(review["blockers"])
    assert not review["entry_blockers"]


def test_entry_only_start_keeps_sell_guard_and_does_not_issue_approval(service, monkeypatch):
    monkeypatch.setattr(service, "preflight", lambda: {
        "status": "ready_for_explicit_approval", "review_digest": "isolated",
        "account": {"equity": 134.7024}, "entry_blockers": [LOW_CASH],
    })
    class TestClock:
        @staticmethod
        def now(tz=None):
            return MARKET_OPEN
    monkeypatch.setattr(production_service, "datetime", TestClock)
    monkeypatch.setattr(production_service, "conflicting_processes", lambda *_: [])
    monkeypatch.setattr(service.gate, "reason", lambda *_: "")
    started = service.start_live()
    assert started["status"] == "running" and started["submission_enabled"]
    assert started["entry_blockers"] == [LOW_CASH] and not started["entries_enabled"]
    assert service.gate.order_reason(OrderRequest("SYNTH", "buy", qty=1)) == "production_entries_paused"
    assert service.gate.order_reason(OrderRequest("FOREIGN", "sell", qty=1)) == "production_position_not_owned"
    resumed = service.start_live()
    assert not resumed["entries_resumed"]
    assert not service.store.path.exists() and not service.runtime.receipt_path.exists()


def test_cash_recovery_never_resumes_manual_pause_or_invalid_authorization(service, monkeypatch):
    service.controller.state = "running"
    service.factory.mode = "live"
    service.gate.set_submission_enabled(True)
    monkeypatch.setattr(service.gate, "reason", lambda *_: "")
    service.sync_entry_blockers([LOW_CASH])
    assert not service.gate.entries_enabled
    service.sync_entry_blockers([])
    assert service.gate.entries_enabled
    service.stop_entries()
    service.sync_entry_blockers([LOW_CASH])
    service.sync_entry_blockers([])
    assert not service.gate.entries_enabled
    assert service.start_live()["entries_resumed"]
    service.sync_entry_blockers([LOW_CASH])
    monkeypatch.setattr(service.gate, "reason", lambda *_: "production_approval_required")
    service.sync_entry_blockers([])
    assert not service.gate.entries_enabled
