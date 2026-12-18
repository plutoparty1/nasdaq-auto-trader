"""Regression tests: fee-review period expiry must not change binding or revoke consent."""
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import patch

import pytest

from nasdaq_auto_trader import production_fees
from nasdaq_auto_trader.fee_estimate_evidence import build_broker_fee_estimate
from nasdaq_auto_trader.market_hours import EASTERN
from nasdaq_auto_trader.models import AccountSnapshot, Position
from nasdaq_auto_trader.pocket_schedule import RecurringOperation
from nasdaq_auto_trader.production_checks import fee_confirmed
from tests.test_release_lifecycle import ReleaseLifecycleTests as LifecycleFixture


def _make_evidence(account_digest: str, now: datetime) -> dict:
    end = now.astimezone(EASTERN).date()
    buy_dt = (end - timedelta(days=10)).strftime("%Y%m%d")
    buy_sttl = (end - timedelta(days=9)).strftime("%Y%m%d")
    sell_dt = (end - timedelta(days=3)).strftime("%Y%m%d")
    sell_sttl = (end - timedelta(days=2)).strftime("%Y%m%d")
    return {
        "schema_version": 1,
        "account_digest": account_digest,
        "scope": "NASD/USD",
        "checked_at": (now - timedelta(hours=1)).isoformat(),
        "query_from": (end - timedelta(days=29)).strftime("%Y%m%d"),
        "query_to": end.strftime("%Y%m%d"),
        "transactions": {"complete": True, "pages": [{"output1": [
            {"pdno": "SYNTH", "crcy_cd": "USD", "trad_dt": buy_dt, "sttl_dt": buy_sttl,
             "sll_buy_dvsn_cd": "02", "ccld_qty": "1", "ft_ccld_unpr2": "8.49", "tr_frcr_amt2": "8.49",
             "dmst_frcr_fee1": "0.02", "frcr_fee1": "0", "frcr_excc_amt_1": "8.51"},
            {"pdno": "SYNTH", "crcy_cd": "USD", "trad_dt": sell_dt, "sttl_dt": sell_sttl,
             "sll_buy_dvsn_cd": "01", "ccld_qty": "1", "ft_ccld_unpr2": "8.81", "tr_frcr_amt2": "8.81",
             "dmst_frcr_fee1": "0.02", "frcr_fee1": "0.01", "frcr_excc_amt_1": "8.78"},
        ]}]},
        "profits": {"complete": True, "pages": [{
            "output1": [{"ovrs_pdno": "SYNTH", "ovrs_excg_cd": "NASD", "trad_day": sell_dt,
                         "slcl_qty": "1", "avg_sll_unpr": "8.81", "frcr_pchs_amt1": "8.49",
                         "frcr_sll_amt_smtl1": "8.81", "stck_sll_tlex": "0.03", "ovrs_rlzt_pfls_amt": "0.29"}],
            "output2": [{"stck_buy_amt_smtl": "8.49", "stck_sll_amt_smtl": "8.81",
                         "smtl_fee1": "0.03", "ovrs_rlzt_pfls_tot_amt": "0.29"}],
        }]},
    }


@pytest.fixture
def scenario():
    test = LifecycleFixture("test_opening_real_service_does_not_create_trading_authority")
    test.setUp()
    try:
        prepared = datetime.now(UTC) - timedelta(days=31)
        raw = _make_evidence(test.web.account_id, prepared)
        draft = build_broker_fee_estimate(raw, test.web.account_id, prepared)
        (test.app / "fee-review.json").write_text(json.dumps(draft), encoding="utf-8")
        (test.app / "fee-estimate-evidence.json").write_text(json.dumps(raw), encoding="utf-8")
        test.client.get_account = lambda **kw: AccountSnapshot(16.12, 134.7024, 16.12)
        test.client.list_positions = lambda **kw: {"HELD": Position("HELD", 3, 30, 10)}
        with patch("nasdaq_auto_trader.production_checks._readonly_portfolio_counts", return_value=(1, 0, 0, 0)):
            yield test, prepared, raw, draft
    finally:
        test.doCleanups()


def test_expired_broker_estimate_keeps_binding_and_recurring_consent_intact(scenario):
    test, prepared, raw, draft = scenario
    now = prepared + timedelta(days=31)
    assert production_fees.parse_fee_schedule(json.dumps(draft), test.web.account_id, evidence=raw, now=now) is None
    loaded = production_fees.parse_fee_schedule(
        json.dumps(draft), test.web.account_id, evidence=raw, now=now, allow_expired=True
    )
    assert loaded is not None and loaded.commission_rate == draft["commission_rate"]

    real_load = production_fees.load_fee_schedule
    with patch("nasdaq_auto_trader.production_service.load_fee_schedule",
               side_effect=lambda rt, **kw: real_load(rt, now=prepared + timedelta(days=1), **kw)):
        binding_before = asdict(test.web.service._current_binding())
    with patch("nasdaq_auto_trader.production_service.load_fee_schedule",
               side_effect=lambda rt, **kw: real_load(rt, now=now, **kw)):
        binding_after = asdict(test.web.service._current_binding())
    assert binding_before == binding_after
    assert fee_confirmed(test.web.service.runtime) is True

    current_clock = [prepared + timedelta(days=10)]
    schedule = RecurringOperation(test.app / "recurring-consent.json", test.web.service, clock=lambda: current_clock[0])
    schedule.arm(binding_before)
    assert schedule.status()["enabled"] is True

    current_clock[0] = prepared + timedelta(days=31)
    schedule.next_check = current_clock[0] - timedelta(seconds=1)
    schedule.tick(stopped=lambda: False, loss_block=lambda: "")
    assert schedule.status()["enabled"] is True
    assert schedule.last_revoke_reason == ""
    assert schedule.read() is not None


def test_actual_fee_rate_change_still_changes_binding_and_revokes_consent(scenario):
    test, prepared, raw, _ = scenario
    current_clock = [prepared + timedelta(days=10)]
    binding_before = asdict(test.web.service._current_binding())
    schedule = RecurringOperation(test.app / "recurring-consent.json", test.web.service, clock=lambda: current_clock[0])
    schedule.arm(binding_before)

    changed_raw = deepcopy(raw)
    buy_row = changed_raw["transactions"]["pages"][0]["output1"][0]
    buy_row["frcr_fee1"] = "0.05"
    buy_row["frcr_excc_amt_1"] = "8.56"
    new_draft = build_broker_fee_estimate(changed_raw, test.web.account_id, prepared)
    assert new_draft["commission_rate"] != json.loads((test.app / "fee-review.json").read_text(encoding="utf-8"))["commission_rate"]
    (test.app / "fee-review.json").write_text(json.dumps(new_draft), encoding="utf-8")
    (test.app / "fee-estimate-evidence.json").write_text(json.dumps(changed_raw), encoding="utf-8")

    binding_after = asdict(test.web.service._current_binding())
    assert binding_before != binding_after

    schedule.next_check = current_clock[0] - timedelta(seconds=1)
    schedule.tick(stopped=lambda: False, loss_block=lambda: "")
    assert schedule.status()["enabled"] is False
    assert schedule.last_revoke_reason == "binding_changed"


def test_tampered_fee_review_is_still_rejected_even_with_allow_expired(scenario):
    test, prepared, raw, draft = scenario
    tampered = dict(draft)
    tampered["commission_rate"] = 0.0001
    (test.app / "fee-review.json").write_text(json.dumps(tampered), encoding="utf-8")
    assert production_fees.load_fee_schedule(test.web.service.runtime, allow_expired=True) is None
    assert fee_confirmed(test.web.service.runtime) is False


def test_preflight_passes_cleanly_with_refreshed_fee_review(scenario):
    test, _, _, _ = scenario
    now = datetime.now(UTC)
    fresh_raw = _make_evidence(test.web.account_id, now)
    fresh_draft = build_broker_fee_estimate(fresh_raw, test.web.account_id, now)
    (test.app / "fee-review.json").write_text(json.dumps(fresh_draft), encoding="utf-8")
    (test.app / "fee-estimate-evidence.json").write_text(json.dumps(fresh_raw), encoding="utf-8")
    state = test.web.prepare_on()
    assert state["can_confirm"] is True
    assert "actual_fee_review_required" not in state["blocker_codes"]
    assert state["fee_profile"]["effective_from"] == fresh_draft["effective_from"]
    assert state["fee_profile"]["effective_to"] == fresh_draft["effective_to"]
