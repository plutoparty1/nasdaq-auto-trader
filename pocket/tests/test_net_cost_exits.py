from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import pytest

from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.automatic_entry_eligibility import EntryEligibilityContext
from nasdaq_auto_trader.automatic_risk import AutomaticRiskLimits
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, PositionHighWater
from nasdaq_auto_trader.net_execution_costs import NetExecutionCostModel
from nasdaq_auto_trader.risk import RiskConfig, RiskManager
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.settled_fee_collection import collect_pages, TRANSACTIONS
from nasdaq_auto_trader.settled_fee_observations import FeeObservationError, parse_fee_observations
from tests.test_holding_exit_policy import Market, apac_data, engine, quote

NOW = datetime(2026, 10, 23, 14, tzinfo=timezone.utc)
ACCOUNT = AccountSnapshot(100, 100, 100)


def payload():
    return json.loads((Path(__file__).parent / "fixtures/settled-fees-20261023.json").read_text(encoding="utf-8"))


def observations():
    return parse_fee_observations(payload(), "test-account", NOW)


def model(*, evidence=True, **changes):
    args = dict(commission_rate=.003, minimum_fee=.02, sell_tax_rate=.0001, slippage_rate=.001,
                observations=observations() if evidence else None,
                risk=RiskConfig(risk_per_trade_pct=.01, estimated_roundtrip_cost_pct=.008,
                                estimated_roundtrip_minimum_cost_usd=.11, estimated_sell_tax_pct=.0001))
    args.update(changes)
    return NetExecutionCostModel(**args)


def test_actual_settlement_fees_and_rounding_are_reconciled():
    data = observations()
    assert len(data.trades) == 12
    assert data.total_charges == Decimal(".56")
    assert data.realized_charges == Decimal(".53")
    assert data.paid_buy_cost("WHF", 1, 7.5, "2026-10-20") == Decimal(".01")
    assert data.paid_buy_cost("APAC", 1, 10.3, "2026-10-20") == Decimal(".02")
    # Broker transaction amounts round to cents, while fill prices have more decimals.
    assert any(Decimal(row["price"]) * Decimal(row["quantity"]) != Decimal(row["amount"]) for row in data.trades)


def test_missing_or_ambiguous_buy_identity_never_claims_actual_paid_cost():
    data = observations()
    assert data.paid_buy_cost("WHF", 1, 7.5) is None
    assert data.paid_buy_cost("WHF", 1, 7.5, "2026-10-21") is None
    duplicate = replace(data, trades=data.trades + tuple(row for row in data.trades if row["symbol"] == "WHF"))
    assert duplicate.paid_buy_cost("WHF", 1, 7.5, "2026-10-20") is None


@pytest.mark.parametrize("corruption", ["missing_fee", "settlement", "profit", "account", "incomplete", "nan", "negative_fee"])
def test_unverified_fees_are_not_silently_treated_as_zero(corruption):
    p = payload()
    row = p["transactions"]["pages"][0]["output1"][0]
    if corruption == "missing_fee": del row["dmst_frcr_fee1"]
    elif corruption == "settlement": row["frcr_excc_amt_1"] = "999"
    elif corruption == "profit": p["profits"]["pages"][0]["output2"][0]["smtl_fee1"] = "999"
    elif corruption == "account": p["account_digest"] = "wrong-account"
    elif corruption == "incomplete": p["transactions"]["complete"] = False
    elif corruption == "nan": row["frcr_fee1"] = "NaN"
    elif corruption == "negative_fee": row["frcr_fee1"] = "-.01"
    with pytest.raises(FeeObservationError):
        parse_fee_observations(p, "test-account", NOW)


def test_new_buy_without_fresh_actual_fee_observations_is_blocked():
    bars, config = apac_data()
    for costs in [model(evidence=False), model(observations=replace(observations(), checked_at=NOW-timedelta(days=3)))]:
        reason, _ = costs.check_entry("APAC", 1, 10.3, 10.29, 10.3, bars,
                                     replace(config, atr_take_profit_floor_pct=.02), ACCOUNT, NOW)
        assert reason == "entry_settled_fee_evidence_unavailable"


def test_small_target_cannot_pay_costs_but_larger_target_can():
    bars, config = apac_data()
    config = replace(config, atr_take_profit_floor_pct=.02)
    reason, bad = model().check_entry("TEST", 1, 5, 4.94, 5, bars, config, ACCOUNT, NOW)
    assert reason == "entry_net_profit_nonpositive"
    assert Decimal(bad["net_profit"]) <= 0
    reason, good = model().check_entry("APAC", 1, 10.3, 10.29, 10.3, bars, config, ACCOUNT, NOW)
    assert reason == "" and Decimal(good["net_profit"]) > 0
    assert Decimal(good["total_cost"]) >= Decimal(good["reserve_floor"])


def test_exact_break_even_is_rejected_without_float_roundoff():
    bars, config = apac_data()
    history = replace(observations(), domestic_rate_upper=Decimal(0), foreign_sell_floor=Decimal(".01"))
    costs = model(commission_rate=0, minimum_fee=0, slippage_rate=0, sell_tax_rate=0, observations=history, risk=None)
    reason, result = costs.check_entry("TEST", 1, 10, 9.81, 10, bars,
                                      replace(config, atr_take_profit_floor_pct=.02), ACCOUNT, NOW)
    assert Decimal(result["net_profit"]) == 0
    assert reason == "entry_net_profit_nonpositive"


def test_costs_are_rechecked_against_unchanged_risk_budget():
    bars, config = apac_data()
    costs = model(risk=RiskConfig(risk_per_trade_pct=.001))
    reason, _ = costs.check_entry("APAC", 1, 10.3, 10.29, 10.3, bars,
                                  replace(config, atr_take_profit_floor_pct=.02), ACCOUNT, NOW)
    assert reason == "entry_cost_risk_capacity"


def test_entry_target_is_policy_threshold_not_expected_market_return():
    bars, config = apac_data()
    config = replace(config, atr_take_profit_floor_pct=.02)
    assert model().target_price(10.3, bars, config) == Decimal("10.506")
    estimate = model().estimate("WHF", 1, 7.5, 7.95, 7.95, 7.97, entry_date="2026-10-20")
    assert estimate.buy_fee == Decimal(".01")
    assert estimate.buy_fee_source == "actual_settled_buy_charge"
    assert estimate.net_profit > 0


def test_same_day_true_profit_exit_does_not_wait_two_sessions(tmp_path):
    market = Market(now=NOW, bid=10.90)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model()
    result = trader.run_once()[0]
    assert result["decision"].reasons == ["fixed_take_profit"]
    assert result["response"]["status"] == "dry_run"
    assert result["exit_evidence"]["observation"]["classification"] == "net_profit_exit"
    assert result["exit_evidence"]["observation"]["confirmations_required"] == 0


def test_profit_exit_does_not_depend_on_decline_state_health(tmp_path):
    market = Market(now=NOW)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model()
    trader.run_once()
    trader._holding_exit_store.path.write_text("broken", encoding="utf-8")
    market.bid = 10.90
    result = trader.run_once()[0]
    assert result["response"]["status"] == "dry_run"
    assert result["exit_evidence"]["observation"]["classification"] == "net_profit_exit"


def test_trailing_signal_with_net_loss_is_not_called_profit(tmp_path):
    market = Market(now=NOW, bid=10.31)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model()
    trader.trading_session_state.position_high_water["APAC"] = PositionHighWater(10.3, 10.6)
    result = trader.run_once()[0]
    assert result["order"] is None
    assert "profit_after_cost_nonpositive" in result["decision"].reasons


def test_decline_still_waits_and_emergency_still_does_not(tmp_path):
    market = Market(now=NOW, bid=10.18)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model(evidence=False)
    ordinary = trader.run_once()[0]
    assert ordinary["order"] is None and "entry_day_observation" in ordinary["decision"].reasons
    market.bid = 9.98
    emergency = trader.run_once()[0]
    assert emergency["decision"].reasons == ["fixed_stop_loss"]
    assert emergency["response"]["status"] == "dry_run"


def test_profit_disappearing_before_submission_cancels_prepared_exit(tmp_path):
    market = Market(now=NOW, bid=10.90)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model()
    trader._prepare_exit_positions(market.positions)
    trader._exit_bars["APAC"] = apac_data()[0]
    market.bid = 10.30
    _, reason = trader._exit_submit_check(OrderRequest("APAC", "sell", qty=1))
    assert reason == "exit_signal_changed"


def test_pagination_continues_but_missing_continuation_cannot_look_complete():
    class Client:
        def __init__(self, broken=False): self.calls=[]; self.broken=broken
        def _request(self, method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            return {"output1": [], "output2": [], "tr_cont": "M", "ctx_area_nk100": "" if self.broken else "same", "ctx_area_fk100": "x"}
    client=Client()
    with pytest.raises(FeeObservationError): collect_pages(client, TRANSACTIONS, "CTOS4001R", {}, "100")
    assert len(client.calls) == 2 and all(call[0] == "GET" for call in client.calls)
    with pytest.raises(FeeObservationError): collect_pages(Client(True), TRANSACTIONS, "CTOS4001R", {}, "100")


def entry_engine(tmp_path, *, target=.02):
    market = Market(now=NOW, bid=4.99)
    market.positions = {}
    bars, _ = apac_data()
    scale = 5 / bars[-1].close
    bars = [replace(row, open=row.open*scale, high=row.high*scale, low=row.low*scale, close=row.close*scale) for row in bars]
    market.get_stock_bars = lambda *args, **kwargs: {"APAC": bars}
    trader = engine(tmp_path, market)
    risk = RiskConfig(integer_quantity_enabled=True, min_order_notional=0, max_position_pct=.30,
                      risk_per_trade_pct=.01, max_position_qty=1,
                      estimated_roundtrip_cost_pct=.008, estimated_roundtrip_minimum_cost_usd=.11)
    strategy = replace(trader.config.strategy, take_profit_pct=target, atr_take_profit_multiplier=0)
    trader.config = replace(trader.config, strategy=strategy, risk=risk)
    trader.strategy, trader.risk_manager = TechnicalStrategy(strategy), RiskManager(risk)
    trader.execution_cost_model = model(risk=risk)
    return trader, market, bars


def test_full_engine_blocks_cost_negative_buy_and_allows_positive_plan(tmp_path):
    trader, market, _ = entry_engine(tmp_path / "negative")
    blocked = trader.run_once()[0]
    assert blocked["order"] is None and "entry_net_profit_nonpositive" in blocked["decision"].reasons
    trader, market, _ = entry_engine(tmp_path / "positive", target=.05)
    allowed = trader.run_once()[0]
    assert allowed["decision"].action == "buy"
    assert allowed["response"]["status"] == "dry_run"
    assert Decimal(allowed["entry_cost_evidence"]["final_cost_check"]["net_profit"]) > 0


def test_quote_cost_deterioration_before_submission_blocks_buy(tmp_path):
    trader, market, _ = entry_engine(tmp_path, target=.025)
    calls = []
    def changing_quote(symbol):
        calls.append(symbol)
        return quote(NOW, 4.99 if len(calls) == 1 else 4.91, 5)
    market.get_best_quote = changing_quote
    result = trader.run_once()[0]
    assert result["response"]["status"] == "blocked"
    assert result["response"]["reason"] == "entry_net_profit_nonpositive"
    assert Decimal(result["entry_cost_evidence"]["final_cost_check"]["net_profit"]) <= 0


def test_cost_ineligible_candidate_is_removed_before_ranking(tmp_path):
    trader, _, bars = entry_engine(tmp_path)
    context = EntryEligibilityContext(ACCOUNT, {}, entry_prices={"APAC":5}, entry_quotes={"APAC":(4.99,5)},
                                      cost_checker=trader._selection_cost_check)
    result = context.evaluate(trader.config, {"APAC":bars}, AutomaticRiskLimits(.3,.3,35,0,.01), NOW)
    assert not result.eligible_symbols
    assert "entry_cost:APAC:entry_net_profit_nonpositive" in result.warnings


def test_expired_fee_observation_does_not_freeze_profitable_existing_holding(tmp_path):
    market = Market(now=NOW, bid=10.9)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model(observations=replace(observations(), checked_at=NOW-timedelta(days=3)))
    result = trader.run_once()[0]
    assert result["response"]["status"] == "dry_run"


def test_profit_bypass_cannot_bypass_live_order_authorization(tmp_path):
    market = Market(now=NOW, bid=10.9)
    trader = engine(tmp_path, market)
    trader.execution_cost_model = model()
    trader._prepare_exit_positions(market.positions)
    trader._exit_bars["APAC"] = apac_data()[0]
    trader.config = replace(trader.config, mode="live", allow_live_trading=True, live_environment_authorized=True)
    result = trader._submit_or_block_order(OrderRequest("APAC", "sell", qty=1, limit_price=10.9))
    assert result["status"] == "blocked" and result.get("submitted_order") is not True


def test_old_query_cannot_be_made_fresh_by_changing_its_fetch_timestamp():
    p = payload()
    p["checked_at"] = NOW.isoformat()
    with pytest.raises(FeeObservationError, match="window_invalid"):
        parse_fee_observations(p, "test-account", NOW)


def test_fee_evidence_expiry_during_authorization_still_blocks_wire(tmp_path):
    trader, _, _ = entry_engine(tmp_path, target=.05)
    trader.execution_cost_model = model(observations=replace(observations(), checked_at=NOW-timedelta(hours=48)+timedelta(seconds=1)))
    trader._clock = lambda: NOW + timedelta(seconds=2)
    reason = trader._entry_cost_freshness_block(OrderRequest("APAC", "buy", qty=1, limit_price=5))
    assert reason == "entry_settled_fee_evidence_unavailable"
