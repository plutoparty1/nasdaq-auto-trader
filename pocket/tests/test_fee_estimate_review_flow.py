"""Offline approval lifecycle with exact broker evidence and no live broker."""
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from nasdaq_auto_trader.fee_estimate_evidence import build_broker_fee_estimate
from nasdaq_auto_trader.market_hours import EASTERN
from nasdaq_auto_trader.models import AccountSnapshot, Position
from nasdaq_auto_trader.net_execution_costs import NetExecutionCostModel
from tests.test_release_lifecycle import ReleaseLifecycleTests as LifecycleFixture


@pytest.fixture
def scenario():
    test = LifecycleFixture("test_opening_real_service_does_not_create_trading_authority")
    test.setUp()
    try:
        now = datetime.now(UTC)
        raw = json.loads((Path(__file__).parent/"fixtures/settled-fees-20261105.json").read_text(encoding="utf-8"))
        end = datetime.strptime(raw["query_to"], "%Y%m%d").date()
        delta = now.astimezone(EASTERN).date() - end
        def shift(old): return (datetime.strptime(old,"%Y%m%d").date()+delta).strftime("%Y%m%d")
        raw.update(checked_at=now.isoformat(), account_digest=test.web.account_id,
                   query_from=shift(raw["query_from"]), query_to=shift(raw["query_to"]))
        for page in raw["transactions"]["pages"]:
            for row in page["output1"]:
                row["trad_dt"], row["sttl_dt"] = shift(row["trad_dt"]), shift(row["sttl_dt"])
        for page in raw["profits"]["pages"]:
            for row in page["output1"]: row["trad_day"] = shift(row["trad_day"])
        draft = build_broker_fee_estimate(raw, test.web.account_id, now)
        (test.app/"fee-review.json").write_text(json.dumps(draft), encoding="utf-8")
        (test.app/"fee-estimate-evidence.json").write_text(json.dumps(raw), encoding="utf-8")
        test.client.get_account = lambda **kw: AccountSnapshot(16.12, 134.7024, 16.12)
        test.client.list_positions = lambda **kw: {"HELD": Position("HELD", 3, 30, 10)}
        with patch("nasdaq_auto_trader.production_checks._readonly_portfolio_counts", return_value=(1,0,0,0)):
            yield test
    finally:
        test.doCleanups()


def test_prepared_estimate_has_no_approval_and_only_one_explicit_confirm_arms(scenario):
    web = scenario.web
    state = web.prepare_on()
    assert state["can_confirm"] and not state["automatic"]["enabled"] and not state["on"]
    assert not web.schedule.path.exists() and not web.service.runtime.receipt_path.exists()
    assert state["fee_profile"]["estimated"] is True
    assert state["fee_profile"]["estimate_source"] == "broker_observed_estimate"
    assert state["effective_limits"]["entry_blockers"] == ["budget_cannot_afford_minimum_share"]
    assert not web.review["fee_review_confirmed"] and not web.review["fee_basis_accepted"]
    with pytest.raises(ValueError): web.turn_on(state["review_digest"], False)
    armed = web.turn_on(state["review_digest"], True)
    assert armed["automatic"]["enabled"] and not armed["on"]
    assert not web.service.runtime.receipt_path.exists()


def test_evidence_file_change_after_review_requires_new_review(scenario):
    web = scenario.web
    state = web.prepare_on()
    assert state["can_confirm"]
    proof = scenario.app/"fee-estimate-evidence.json"
    proof.write_text(proof.read_text(encoding="utf-8")+"\n", encoding="utf-8")
    blocked = web.turn_on(state["review_digest"], True)
    assert not blocked["automatic"]["enabled"]
    assert "preflight_review_changed" in blocked["blocker_codes"]


def test_bound_observed_sell_floor_survives_missing_rolling_evidence():
    model = NetExecutionCostModel(commission_rate=.0036, minimum_fee=.02, sell_tax_rate=.0001,
                                  slippage_rate=0, sell_charge_floor=.05)
    costs = model.estimate("TEST",1,10,11,11,11)
    assert str(costs.sell_charges) == "0.05"
