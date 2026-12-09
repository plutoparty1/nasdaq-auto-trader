from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import pocket_jobs, settled_fee_collection
from nasdaq_auto_trader.settled_fee_observations import FeeObservationError, parse_fee_observations

PAYLOAD = Path(__file__).parent / "fixtures/settled-fees-20261105.json"
NOW = datetime.fromisoformat(json.loads(PAYLOAD.read_text())["checked_at"])


def payload():
    return json.loads(PAYLOAD.read_text())


def recalculate_summary(p):
    rows = p["profits"]["pages"][0]["output1"]
    p["profits"]["pages"][0]["output2"] = [{dest: str(sum((Decimal(row[src]) for row in rows), Decimal(0)))
        for src, dest in (("frcr_pchs_amt1", "stck_buy_amt_smtl"), ("frcr_sll_amt_smtl1", "stck_sll_amt_smtl"),
                         ("stck_sll_tlex", "smtl_fee1"), ("ovrs_rlzt_pfls_amt", "ovrs_rlzt_pfls_tot_amt"))}]


def profit(p, symbol):
    return next(row for row in p["profits"]["pages"][0]["output1"] if row["ovrs_pdno"] == symbol)


def test_real_broker_regression_keeps_purchase_charges_separate_from_realized_sale_costs():
    observed = parse_fee_observations(payload(), "test-account", NOW)
    assert len(observed.trades) == 9
    assert observed.total_charges == Decimal(".26")
    assert observed.realized_charges == Decimal(".21")
    assert observed.paid_buy_cost("WHF", 1, 7.5, "2026-10-20") == Decimal(".01")
    assert observed.paid_buy_cost("CFFN", 1, 8.49, "2026-10-27") == Decimal(".02")
    whf = next(row for row in observed.sale_reconciliation if row["symbol"] == "WHF")
    assert Decimal(whf["settled_sale_charges"]) == Decimal(whf["broker_realized_sale_costs"]) == Decimal(".02")
    assert len(observed.sale_reconciliation) == 4


@pytest.mark.parametrize("corruption", ["quantity", "symbol", "date", "amount", "sale_fee", "duplicate", "buy_settlement"])
def test_wrong_sales_or_settlements_still_fail_with_self_consistent_profit_totals(corruption):
    p = payload(); row = profit(p, "WHF")
    if corruption == "quantity": row["slcl_qty"] = "2"; row["avg_sll_unpr"] = "3.955"
    elif corruption == "symbol": row["ovrs_pdno"] = "OTHER"
    elif corruption == "date": row["trad_day"] = "20261024"
    elif corruption == "amount":
        row["avg_sll_unpr"] = row["frcr_sll_amt_smtl1"] = "7.92"; row["ovrs_rlzt_pfls_amt"] = ".40"
    elif corruption == "sale_fee": row["stck_sll_tlex"] = ".01"; row["ovrs_rlzt_pfls_amt"] = ".40"
    elif corruption == "duplicate": p["profits"]["pages"][0]["output1"].append(deepcopy(row))
    elif corruption == "buy_settlement": p["transactions"]["pages"][0]["output1"][1]["frcr_excc_amt_1"] = "20.61"
    recalculate_summary(p)
    with pytest.raises(FeeObservationError): parse_fee_observations(p, "test-account", NOW)


def test_unsettled_reentry_does_not_mix_today_profit_quantity_with_old_settled_sales():
    p = payload()
    sale = deepcopy(next(r for r in p["transactions"]["pages"][0]["output1"]
                         if r["pdno"] == "WHF" and r["sll_buy_dvsn_cd"] == "01"))
    sale.update(trad_dt="20261105", sttl_dt="20261106", ft_ccld_unpr2="8", tr_frcr_amt2="8", frcr_excc_amt_1="7.98")
    p["transactions"]["pages"][0]["output1"].append(sale)
    realized = deepcopy(profit(p, "WHF"))
    realized.update(trad_day="20261105", avg_sll_unpr="8", frcr_sll_amt_smtl1="8", ovrs_rlzt_pfls_amt=".48")
    p["profits"]["pages"][0]["output1"].append(realized); recalculate_summary(p)
    observed = parse_fee_observations(p, "test-account", NOW)
    assert len(observed.trades) == 9
    assert observed.total_charges == Decimal(".26")


def test_failure_preserves_previous_fee_cache_and_success_writes_validated_evidence(tmp_path, monkeypatch):
    destination = tmp_path / "fees.json"; destination.write_text("original")
    def fail(*a, **k): raise FeeObservationError("fee_settlement_mismatch")
    monkeypatch.setattr(settled_fee_collection, "collect_fee_snapshot", fail)
    with pytest.raises(FeeObservationError):
        settled_fee_collection.refresh_fee_observations(None, output=destination, now=NOW)
    assert destination.read_text() == "original"
    monkeypatch.setattr(settled_fee_collection, "collect_fee_snapshot", lambda *a, **k: payload())
    observed = settled_fee_collection.refresh_fee_observations(None, output=destination, now=NOW)
    assert observed.fresh(NOW) and json.loads(destination.read_text())["account_digest"] == "test-account"


def jobs_fixture(tmp_path, monkeypatch, *, is_open=False, current=True, due=True):
    runtime = SimpleNamespace(state_root=tmp_path, config=object())
    web = SimpleNamespace(service=SimpleNamespace(runtime=runtime))
    jobs = pocket_jobs.BackgroundJobs(web)
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None): return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    clock = [1000.0]; scheduled = []
    class Thread:
        def __init__(self, *, target, name, daemon): self.target = target; self.name = name
        def start(self): scheduled.append(self)
        def is_alive(self): return False
    monkeypatch.setattr(pocket_jobs, "datetime", Frozen)
    monkeypatch.setattr(pocket_jobs.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pocket_jobs.threading, "Thread", Thread)
    monkeypatch.setattr(pocket_jobs, "regular_market_session", lambda _: SimpleNamespace(is_open=is_open))
    monkeypatch.setattr(pocket_jobs, "latest_completed_market_date", lambda _: "2026-11-04")
    monkeypatch.setattr(jobs, "_fee_refresh_due", lambda _: due)
    if current:
        from nasdaq_auto_trader.pocket_research import RESEARCH_PROTOCOL
        jobs.state.update(completed_market_date="2026-11-04", directory_checked_date=NOW.date().isoformat(),
                          result={"protocol": RESEARCH_PROTOCOL})
    return jobs, clock, scheduled


@pytest.mark.parametrize("is_open,current,due,target", [
    (False, True, True, "refresh_settled_fees"), (True, True, True, "refresh_settled_fees"),
    (True, False, True, "refresh_settled_fees"), (False, False, True, "run"),
    (False, True, False, None), (True, False, False, None)])
def test_fee_retry_is_independent_of_completed_research_and_never_runs_research_during_session(
        tmp_path, monkeypatch, is_open, current, due, target):
    jobs, clock, scheduled = jobs_fixture(tmp_path, monkeypatch, is_open=is_open, current=current, due=due)
    jobs.tick()
    assert [thread.target.__name__ for thread in scheduled] == ([target] if target else [])


def test_failed_fee_refresh_retries_after_backoff_without_duplicate_threads(tmp_path, monkeypatch):
    jobs, clock, scheduled = jobs_fixture(tmp_path, monkeypatch)
    jobs.tick(); jobs.tick(); assert len(scheduled) == 1
    clock[0] += 900; jobs.tick(); assert len(scheduled) == 2
    jobs.thread = SimpleNamespace(is_alive=lambda: True)
    clock[0] += 900; jobs.tick(); assert len(scheduled) == 2


def test_previous_research_protocol_runs_once_after_upgrade_outside_market(tmp_path, monkeypatch):
    jobs, clock, scheduled = jobs_fixture(tmp_path, monkeypatch, due=False)
    jobs.state["result"] = {"protocol": "composite-ranking-daily-proxy-holdout-v2"}
    jobs.tick()
    assert [thread.target.__name__ for thread in scheduled] == ["run"]
    from nasdaq_auto_trader.pocket_research import RESEARCH_PROTOCOL
    jobs.state["result"] = {"protocol": RESEARCH_PROTOCOL}
    clock[0] += 900
    jobs.tick()
    assert len(scheduled) == 1


@pytest.mark.parametrize("hours,due", [(0, False), (23, False), (24, True), (49, True)])
def test_actual_cache_age_controls_refresh_schedule(tmp_path, monkeypatch, hours, due):
    runtime = SimpleNamespace(state_root=tmp_path, config=object())
    jobs = pocket_jobs.BackgroundJobs(SimpleNamespace(service=SimpleNamespace(runtime=runtime)))
    import nasdaq_auto_trader.live_authorization as authorization
    monkeypatch.setattr(authorization, "broker_authorization_digest", lambda _: "test-account")
    cache = settled_fee_collection.fee_cache_path(runtime); cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(payload()))
    assert jobs._fee_refresh_due(NOW + timedelta(hours=hours)) == due
    cache.write_text("broken")
    assert jobs._fee_refresh_due(NOW)


def test_retry_failure_records_validation_code_and_success_completes_health(tmp_path, monkeypatch):
    events = []
    health = SimpleNamespace(mark=lambda *a, **k: events.append(("mark", a, k)),
                             error=lambda *a: events.append(("error", a, {})))
    jobs = pocket_jobs.BackgroundJobs(SimpleNamespace(service=SimpleNamespace(runtime=SimpleNamespace(state_root=tmp_path)), health=health))
    def fail(*a): raise FeeObservationError("fee_sale_charges_mismatch")
    monkeypatch.setattr(settled_fee_collection, "refresh_fee_observations", fail)
    assert jobs.refresh_settled_fees() is False
    assert jobs.state["settled_fees"]["validation_code"] == "fee_sale_charges_mismatch"
    observed = parse_fee_observations(payload(), "test-account", NOW)
    monkeypatch.setattr(settled_fee_collection, "refresh_fee_observations", lambda _: observed)
    assert jobs.refresh_settled_fees() is True
    assert jobs.state["settled_fees"]["checked_at"] == observed.checked_at.isoformat()
    assert events[-1] == ("mark", ("settled_fees",), {"details": {"trades": 9}})
