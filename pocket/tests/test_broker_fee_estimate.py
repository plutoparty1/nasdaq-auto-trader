from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import production_fees
from nasdaq_auto_trader.fee_estimate_evidence import build_broker_fee_estimate
from nasdaq_auto_trader.settled_fee_observations import FeeObservationError


ACCOUNT = "isolated-account-digest"
PREPARED = datetime(2026, 11, 17, 14, tzinfo=UTC)


@pytest.fixture
def raw():
    return {
        "schema_version": 1, "account_digest": ACCOUNT, "scope": "NASD/USD",
        "checked_at": "2026-11-17T13:00:00+00:00", "query_from": "20261019", "query_to": "20261117",
        "transactions": {"complete": True, "pages": [{"output1": [
            {"pdno": "SYNTH", "crcy_cd": "USD", "trad_dt": "20261027", "sttl_dt": "20261028",
             "sll_buy_dvsn_cd": "02", "ccld_qty": "1", "ft_ccld_unpr2": "8.49", "tr_frcr_amt2": "8.49",
             "dmst_frcr_fee1": "0.02", "frcr_fee1": "0", "frcr_excc_amt_1": "8.51"},
            {"pdno": "SYNTH", "crcy_cd": "USD", "trad_dt": "20261104", "sttl_dt": "20261105",
             "sll_buy_dvsn_cd": "01", "ccld_qty": "1", "ft_ccld_unpr2": "8.81", "tr_frcr_amt2": "8.81",
             "dmst_frcr_fee1": "0.02", "frcr_fee1": "0.01", "frcr_excc_amt_1": "8.78"},
        ]}]},
        "profits": {"complete": True, "pages": [{
            "output1": [{"ovrs_pdno": "SYNTH", "ovrs_excg_cd": "NASD", "trad_day": "20261104",
                         "slcl_qty": "1", "avg_sll_unpr": "8.81", "frcr_pchs_amt1": "8.49",
                         "frcr_sll_amt_smtl1": "8.81", "stck_sll_tlex": "0.03", "ovrs_rlzt_pfls_amt": "0.29"}],
            "output2": [{"stck_buy_amt_smtl": "8.49", "stck_sll_amt_smtl": "8.81",
                         "smtl_fee1": "0.03", "ovrs_rlzt_pfls_tot_amt": "0.29"}],
        }]},
    }


def test_proposal_is_conservative_exact_repeatable_and_not_user_acceptance(raw):
    proposal = build_broker_fee_estimate(raw, ACCOUNT, PREPARED)
    assert proposal["commission_rate"] == .0036
    assert proposal["minimum_fee_usd"] == .02 and proposal["tax_rate"] == .0001
    assert proposal["sell_charge_floor_usd"] == .01
    assert proposal["evidence_trade_count"] == 2
    assert proposal["evidence_digest"] in proposal["source"]
    assert proposal["effective_from"] == "2026-11-17" and proposal["effective_to"] == "2026-12-17"
    assert proposal["confirmed"] is False and proposal["estimate_accepted"] is False
    assert "reviewed_at" not in proposal
    text = json.dumps(proposal)
    assert production_fees.parse_fee_schedule(text, ACCOUNT, now=PREPARED) is None
    loaded = production_fees.parse_fee_schedule(text, ACCOUNT, evidence=raw, now=PREPARED)
    assert loaded is not None and loaded.reviewed_at == ""
    assert loaded.sell_charge_floor_usd == .01 and loaded.evidence_trade_count == 2
    assert loaded.evidence_checked_at == raw["checked_at"] and loaded.prepared_at == PREPARED.isoformat()


def test_verified_preparation_snapshot_is_stable_but_schedule_expires(raw):
    proposal = build_broker_fee_estimate(raw, ACCOUNT, PREPARED)
    text = json.dumps(proposal)
    assert production_fees.parse_fee_schedule(text, ACCOUNT, evidence=raw,
                                             now=PREPARED + timedelta(days=25)) is not None
    assert production_fees.parse_fee_schedule(text, ACCOUNT, evidence=raw,
                                             now=PREPARED + timedelta(days=31)) is None
    assert production_fees.parse_fee_schedule(text, ACCOUNT, evidence=raw,
                                             now=PREPARED - timedelta(minutes=1)) is None
    with pytest.raises(FeeObservationError, match="observation_stale"):
        build_broker_fee_estimate(raw, ACCOUNT, PREPARED + timedelta(hours=49))


@pytest.mark.parametrize("key,value", [
    ("commission_rate", .0030),
    ("minimum_fee_usd", 0),
    ("tax_rate", 0),
    ("sell_charge_floor_usd", 0),
    ("confirmed", True),
    ("estimate_accepted", True),
    ("estimate_accepted", 0),
    ("verification_method", "manual_user_verified"),
    ("effective_from", "2026-11-16"),
    ("effective_to", "2026-12-18"),
    ("account_digest", "other-account"),
    ("evidence_digest", "x" * 64),
    ("evidence_path", "elsewhere.json"),
])
def test_proposal_requires_exact_rebuilt_evidence_terms(raw, key, value):
    proposal = build_broker_fee_estimate(raw, ACCOUNT, PREPARED)
    proposal[key] = value
    assert production_fees.parse_fee_schedule(json.dumps(proposal), ACCOUNT, evidence=raw, now=PREPARED) is None


def test_broker_evidence_rejects_other_account_missing_sell_or_changed_snapshot(raw):
    with pytest.raises(FeeObservationError, match="account_or_schema_mismatch"):
        build_broker_fee_estimate(raw, "other", PREPARED)
    proposal = build_broker_fee_estimate(raw, ACCOUNT, PREPARED)
    changed = deepcopy(raw)
    changed["checked_at"] = "2026-11-17T12:00:00+00:00"
    assert production_fees.parse_fee_schedule(json.dumps(proposal), ACCOUNT, evidence=changed, now=PREPARED) is None
    changed["transactions"]["pages"][0]["output1"].pop()
    with pytest.raises(FeeObservationError, match="buy_and_sell_evidence_required"):
        build_broker_fee_estimate(changed, ACCOUNT, PREPARED)


def test_conservative_envelope_keeps_observed_foreign_floor_and_buy_extras(raw):
    buy, sell = raw["transactions"]["pages"][0]["output1"]
    buy.update(frcr_fee1="0.01", frcr_excc_amt_1="8.52")
    sell.update(frcr_fee1="0.04", frcr_excc_amt_1="8.75")
    profits = raw["profits"]["pages"][0]
    profits["output1"][0].update(stck_sll_tlex="0.06", ovrs_rlzt_pfls_amt="0.26")
    profits["output2"][0].update(smtl_fee1="0.06", ovrs_rlzt_pfls_tot_amt="0.26")
    proposal = build_broker_fee_estimate(raw, ACCOUNT, PREPARED)
    assert proposal["commission_rate"] == .0048
    assert proposal["sell_charge_floor_usd"] == .04


def test_loader_reads_fixed_sibling_without_needing_rolling_cache(raw, tmp_path, monkeypatch):
    monkeypatch.setattr(production_fees, "broker_authorization_digest", lambda _: ACCOUNT)
    runtime = SimpleNamespace(app_dir=tmp_path, config=object())
    (tmp_path / "fee-review.json").write_text(json.dumps(build_broker_fee_estimate(raw, ACCOUNT, PREPARED)))
    assert production_fees.load_fee_schedule(runtime, now=PREPARED) is None
    (tmp_path / "elsewhere.json").write_text(json.dumps(raw))
    assert production_fees.load_fee_schedule(runtime, now=PREPARED) is None
    evidence_path = tmp_path / "fee-estimate-evidence.json"
    evidence_path.write_text(json.dumps(raw))
    assert production_fees.load_fee_schedule(runtime, now=PREPARED) is not None
    evidence_path.write_bytes(b" " * (1024 * 1024 + 1))
    assert production_fees.load_fee_schedule(runtime, now=PREPARED) is None


@pytest.mark.parametrize("estimate", [False, True])
def test_legacy_or_manual_schedule_does_not_require_new_evidence(estimate):
    mode = "user_accepted_estimate" if estimate else "manual_account_document"
    value = {"source_kind": mode, "confirmed": not estimate, "estimate_accepted": estimate,
             "verification_method": mode if estimate else "manual_user_verified",
             "account_digest": ACCOUNT, "currency": "USD", "commission_rate": .003,
             "minimum_fee_usd": .02, "tax_rate": .0001, "source": "previous valid schedule",
             "reviewed_at": PREPARED.isoformat(), "effective_from": "2026-11-17", "effective_to": "2026-12-17"}
    schedule = production_fees.parse_fee_schedule(json.dumps(value), ACCOUNT, now=PREPARED)
    assert schedule is not None and schedule.source_kind == mode
    assert schedule.evidence_trade_count is None and schedule.reviewed_at == PREPARED.isoformat()
