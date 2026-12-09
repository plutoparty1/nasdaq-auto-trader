from dataclasses import replace
from datetime import UTC, datetime
import json
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import production_checks
from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.ai_quant_lab.registry_models import StrategyStatus
from nasdaq_auto_trader.automatic_risk import (
    AutomaticRiskBlock,
    AutomaticRiskLimits,
    CycleReservationLedger,
    resolve_automatic_risk_limits,
)
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.production_runtime import ProductionRuntime
from nasdaq_auto_trader.production_sizing import candidate_runtime
from nasdaq_auto_trader.quant_data import symbol_selector
from nasdaq_auto_trader.quant_data.symbol_selector import ResolvedStrategy
from nasdaq_auto_trader.risk import RiskConfig
from tests.ai_quant_fixtures import valid_spec


@pytest.fixture
def approved_runtime(tmp_path, monkeypatch):
    executable = tmp_path / "synthetic-python.exe"
    executable.write_bytes(b"synthetic")
    paths = StrategyArtifactPaths.from_root(tmp_path / "ai")
    paths.ai_config_path.parent.mkdir()
    paths.ai_config_path.write_text(json.dumps({
        "max_single_position_pct": .30, "max_total_exposure_pct": .18,
        "max_order_notional": 32, "max_daily_loss_pct": .0175, "max_orders_per_day": 5,
    }), encoding="utf-8")
    spec = valid_spec()
    spec = replace(spec, position_sizing=replace(spec.position_sizing,
        max_single_position_pct=.27, risk_per_trade_pct=.008))
    resolved = ResolvedStrategy(spec, "synthetic-approved-strategy", StrategyStatus.CHAMPION)
    monkeypatch.setattr(symbol_selector, "resolve_strategy", lambda *args: resolved)
    runtime = ProductionRuntime(tmp_path, tmp_path / "broker-data", executable,
        AppConfig(mode="live", broker="kis", risk=RiskConfig(
            max_position_pct=.29, max_total_exposure_pct=.24, max_order_notional=31, min_order_notional=1,
            risk_per_trade_pct=.007, min_cash_buffer_pct=.12, estimated_roundtrip_cost_pct=.006,
            estimated_roundtrip_minimum_cost_usd=.11)),
        TradingSettings(), paths)
    return runtime, resolved


def test_pocket_cash_mode_preserves_the_effective_single_order_risk_and_cost_caps(approved_runtime):
    raw, resolved = approved_runtime
    (raw.app_dir / "pocket-policy.json").write_text(
        json.dumps(PocketSettings().trading_terms()), encoding="utf-8")
    former = candidate_runtime(replace(raw, config=replace(raw.config, mode="paper")))
    current = candidate_runtime(raw)
    old, risk = former.config.risk, current.config.risk
    assert old.max_total_exposure_pct == .18
    assert risk.cash_only_portfolio is True and risk.max_total_exposure_pct is None
    assert risk.max_position_pct == min(old.max_position_pct, old.max_total_exposure_pct)
    assert risk.max_order_notional == old.max_order_notional == 31
    assert risk.risk_per_trade_pct == old.risk_per_trade_pct == .007
    assert risk.min_cash_buffer_pct == old.min_cash_buffer_pct == .12
    assert risk.estimated_roundtrip_cost_pct == old.estimated_roundtrip_cost_pct
    assert risk.estimated_roundtrip_minimum_cost_usd == old.estimated_roundtrip_minimum_cost_usd
    assert risk.integer_quantity_enabled and not risk.allow_additional_buy
    limits = resolve_automatic_risk_limits(raw.paths, resolved, candidate_risk=risk)
    assert isinstance(limits, AutomaticRiskLimits)
    assert limits.max_total_exposure_pct is None and limits.cash_only_portfolio
    assert limits.max_single_position_pct == .18
    assert limits.max_daily_loss_pct == .0175 and limits.max_orders_per_day == 5


def test_non_pocket_runtime_does_not_inherit_cash_only_from_an_unreviewed_config_flag(approved_runtime):
    raw, _ = approved_runtime
    forged = replace(raw, config=replace(raw.config, risk=replace(
        raw.config.risk, cash_only_portfolio=True, max_total_exposure_pct=None)))
    selected = candidate_runtime(forged)
    assert selected.config.risk.cash_only_portfolio is False
    assert selected.config.risk.max_total_exposure_pct == .18


@pytest.mark.parametrize("risk", [
    RiskConfig(integer_quantity_enabled=True, max_total_exposure_pct=None),
    RiskConfig(integer_quantity_enabled=True, max_total_exposure_pct=.40),
    RiskConfig(integer_quantity_enabled=True, max_total_exposure_pct=.30, cash_only_portfolio=True),
    RiskConfig(integer_quantity_enabled=False, max_total_exposure_pct=None, cash_only_portfolio=True),
])
def test_missing_or_conflicting_exposure_limit_is_not_implicit_cash_mode(approved_runtime, risk):
    runtime, resolved = approved_runtime
    limits = resolve_automatic_risk_limits(runtime.paths, resolved, candidate_risk=risk)
    assert limits == AutomaticRiskBlock("candidate_total_exposure_policy_invalid")


POSITIONS = {"AACI": Position("AACI", 3, 30.315, 10.12),
             "AXIN": Position("AXIN", 1, 10.4005, 10.37)}
ORDER = OrderRequest("SYNTHETIC", "buy", type="limit", qty=1, limit_price=6)
DECISION = TradeDecision("SYNTHETIC", "buy", 8, 6, ["synthetic_signal"], .18)
LEGACY = AutomaticRiskLimits(.30, .30, 35, 6, .01)
CASH = replace(LEGACY, max_total_exposure_pct=None, cash_only_portfolio=True)


def test_cash_ledger_can_size_third_position_above_old_aggregate_cap():
    snapshot = AccountSnapshot(96.68, 137.3955, 96.68)
    ledger = CycleReservationLedger()
    _, old_reason = ledger.apply_limits(ORDER, DECISION, 6, snapshot, POSITIONS,
        LEGACY, 0, snapshot.equity, integer_quantity_enabled=True)
    assert old_reason == "learned_total_exposure_limit_reached"
    accepted, reason = ledger.apply_limits(ORDER, DECISION, 6, snapshot, POSITIONS,
        CASH, 0, snapshot.equity, integer_quantity_enabled=True)
    assert accepted.qty == 1 and reason == ""


def test_cash_ledger_never_counts_holdings_or_excess_buying_power_as_cash():
    ledger = CycleReservationLedger(buy_notional=5)
    _, reason = ledger.apply_limits(ORDER, DECISION, 6, AccountSnapshot(10, 100, 999), POSITIONS,
        CASH, 0, 100, integer_quantity_enabled=True)
    assert reason == "learned_cash_capacity_insufficient"


def test_cash_ledger_does_not_bypass_loss_order_count_or_single_symbol_limits():
    ledger = CycleReservationLedger()
    snapshot = AccountSnapshot(70, 100, 70)
    settings = (
        (CASH, 0, 110, "learned_daily_loss_limit_reached"),
        (CASH, 6, 100, "learned_daily_order_limit_reached"),
        (replace(CASH, max_single_position_pct=.05), 0, 100, "learned_single_position_limit_reached"),
        (replace(CASH, max_order_notional=5), 0, 100, "learned_max_order_notional_reached"),
    )
    for limits, attempts, start, expected in settings:
        _, reason = ledger.apply_limits(ORDER, DECISION, 6, snapshot, POSITIONS,
            limits, attempts, start, integer_quantity_enabled=True)
        assert reason == expected


def test_preflight_displays_cash_only_and_keeps_approval_unissued(approved_runtime, monkeypatch):
    raw, resolved = approved_runtime
    (raw.app_dir / "pocket-policy.json").write_text(
        json.dumps(PocketSettings().trading_terms()), encoding="utf-8")
    selected = candidate_runtime(raw)
    monkeypatch.setattr(production_checks, "resolve_strategy", lambda *args: resolved)
    monkeypatch.setattr(production_checks, "load_default_universe", lambda: None)
    monkeypatch.setattr(production_checks, "universe_freshness", lambda *args: SimpleNamespace(blocked_reason=""))
    monkeypatch.setattr(production_checks, "regular_market_session", lambda *args: SimpleNamespace(is_open=True))
    monkeypatch.setattr(production_checks, "conflicting_processes", lambda *args: [])
    monkeypatch.setattr(production_checks, "_readonly_portfolio_counts", lambda *args: (2, 0, 0, 0))
    monkeypatch.setattr(production_checks, "fee_confirmed", lambda *args: True)

    def readonly_client(runtime, *, read_only):
        assert read_only is True
        return SimpleNamespace(get_account=lambda **kwargs: AccountSnapshot(96.68, 137.3955, 96.68))

    monkeypatch.setattr(production_checks, "make_client", readonly_client)
    review = production_checks.preflight(selected, datetime(2026, 11, 11, 15, tzinfo=UTC))
    assert review["status"] == "ready_for_explicit_approval", review["blockers"]
    assert review["effective_limits"]["total_exposure_pct"] is None
    assert review["effective_limits"]["portfolio_funding_mode"] == "cash_only"
    assert review["account_budget_policy"]["fixed_total_exposure_pct"] is None
    assert review["approval_issued"] is False and review["submitted_order"] is False
