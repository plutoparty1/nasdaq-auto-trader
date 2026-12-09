from datetime import UTC, datetime
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from nasdaq_auto_trader import pocket_research_feedback as evidence
from nasdaq_auto_trader.pocket_jobs import BackgroundJobs

DAY = "2026-11-10"
NOW = datetime(2026, 11, 11, 13, 30, tzinfo=UTC)
ORDER = "2026-11-11T00:31:00+09:00"


def snapshot():
    return {"last_scan": "2026-11-11T22:29:00+09:00", "positions": [{}, {}], "open_orders": [],
        "settings": {"min_price_usd": 5}, "trades": [{"at": ORDER, "side": "buy"}],
        "account_budget": {"status": "available", "cash_usd": 96.68,
            "remaining_total_exposure_usd": .50315, "max_entry_including_fee_usd": .50315}}


def event(key, kind, payload, timestamp=ORDER):
    return json.dumps({"event_id": key, "event_type": kind, "timestamp": timestamp, "payload": payload})


def audit(root, lines):
    target = root / "ai_quant_lab/audit.jsonl"
    target.parent.mkdir(exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def screen(root, **updates):
    target = root / "research/cash-universe.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps({"method": "cash_first", "screen_complete": True,
        "evaluated_at": ORDER, "directory_count": 6, "cash_affordable_count": 4, "plan_candidate_count": 0,
        "evaluated_in_pass": 0, "rows": [{"reason": r} for r in ("price_range", "price_range", "risk_or_budget", "already_held")],
        **updates}), encoding="utf-8")
    return target


def test_feedback_keeps_operational_decisions_selection_attempts_and_fills_separate(tmp_path):
    stale = event("d1", "operational_decision", {"action": "hold", "reasons": ["exit_quote_stale", "exit_quote_stale"]})
    audit_path = audit(tmp_path, [
        stale, stale,
        event("d2", "operational_decision", {"action": "hold", "reasons": ["rsi_overbought", "not_public:user-token"]}),
        event("s1", "selection_completed", {"status": "no_trade", "reason": "entry_eligibility_no_candidates"}),
        event("s2", "selection_blocked", {"reason": "cash_screen_duplicate_symbol"}),
        event("d3", "operational_decision", {"action": "hold", "reasons": ["not_public:user-token"]},
              "2026-11-11T12:00:00+00:00"),
        event("d4", "operational_decision", {"action": "hold"}, "2026-11-12T00:00:00+00:00"),
    ])
    screen_path = screen(tmp_path)
    db_path = tmp_path / "pocket_web/live-account.sqlite3"
    db_path.parent.mkdir()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE buy_attempts(account,day)")
        db.execute("CREATE TABLE buy_attempts_v2(account,day)")
        db.executemany("INSERT INTO buy_attempts VALUES (?,?)", [("own", DAY), ("other", DAY)])
        db.executemany("INSERT INTO buy_attempts_v2 VALUES (?,?)", [("own", DAY), ("own", "2026-11-11")])
    before = {p: p.read_bytes() for p in (audit_path, screen_path, db_path)}
    result = evidence.collect_operations_feedback(tmp_path, snapshot(), now=NOW, market_date=DAY, account_id="own")
    day, = result["sessions"]
    assert day["market_date"] == DAY  # After midnight KST still belongs to the prior US date.
    assert day["selection_completed"] == day["selection_blocked"] == 1
    assert day["selection_reason_counts"] == {"entry_eligibility_no_candidates": 1, "cash_screen_duplicate_symbol": 1}
    assert day["symbol_decisions"] == 2 and day["exit_quote_reason_counts"] == {"exit_quote_stale": 1}
    assert day["new_buy_attempts"] == 2 and day["broker_reported_filled_orders"] == {"buy": 1, "sell": 0}
    assert result["latest_cash_screen"]["row_reason_counts"] == {"price_range": 2, "risk_or_budget": 1, "already_held": 1}
    assert result["latest_cash_screen"]["matches_report_market_date"] is True
    assert result["account_capacity"]["observed_constraints"] == ["entry_capacity_below_minimum_share_price", "position_slots_full"]
    assert result["coverage"]["selection_and_decision_audit"]["duplicate_events"] == 1
    assert result["coverage"]["selection_and_decision_audit"]["invalid_rows"] == 1
    assert result["recorded_stale_exit_quote_decisions"] == 1
    assert "user-token" not in json.dumps(result)
    assert before == {p: p.read_bytes() for p in before}


def test_stale_snapshot_and_incomplete_screen_do_not_assert_present_capacity_block(tmp_path):
    state = {**snapshot(), "last_scan": "2026-11-11T22:00:00+09:00"}
    screen(tmp_path, rows=None, cash_affordable_count=0)
    result = evidence.collect_operations_feedback(tmp_path, state, now=NOW, market_date=DAY, account_id="own")
    assert result["account_capacity"]["status"] == "stale_or_unavailable"
    assert not result["account_capacity"]["observed_constraints"]
    assert result["latest_cash_screen"]["status"] == "incomplete"
    assert result["latest_cash_screen"]["row_reason_counts"] is None
    assert result["coverage"]["selection_and_decision_audit"]["status"] == "missing"
    assert result["coverage"]["buy_attempt_ledger"] == "unavailable"
    assert result["sessions"][0]["new_buy_attempts"] is None
    assert not (tmp_path / "pocket_web").exists()


def test_bounded_tail_discloses_truncation_without_counting_cut_record(tmp_path, monkeypatch):
    discarded = event("old", "operational_decision", {"action": "hold", "reasons": ["exit_quote_stale"], "pad": "x" * 300})
    retained = event("new", "selection_completed", {"status": "no_trade"})
    audit(tmp_path, [discarded, retained])
    monkeypatch.setattr(evidence, "MAX_AUDIT_BYTES", len(retained) + 20)
    result = evidence.collect_operations_feedback(tmp_path, snapshot(), now=NOW, market_date=DAY)
    coverage = result["coverage"]["selection_and_decision_audit"]
    assert coverage["status"] == "partial" and coverage["truncated"]
    assert coverage["bytes_read"] <= evidence.MAX_AUDIT_BYTES
    assert result["sessions"][0]["selection_completed"] == 1
    assert result["recorded_symbol_decisions"] == 0


def test_old_cash_screen_is_disclosed_not_used_to_explain_latest_session(tmp_path):
    screen(tmp_path, evaluated_at="2026-11-09T15:00:00+00:00")
    result = evidence.collect_operations_feedback(tmp_path, snapshot(), now=NOW, market_date=DAY)
    assert result["latest_cash_screen"]["market_date"] == "2026-11-09"
    assert not result["latest_cash_screen"]["matches_report_market_date"]
    assert "latest_cash_screen_has_no_entry_plans" not in result["diagnostics"]


def test_intentional_capacity_skip_is_not_a_failed_or_completed_screen(tmp_path):
    screen(tmp_path, screen_status="skipped_no_entry_capacity", screen_complete=False,
        cash_affordable_count=None, rows=[], entry_capacity_usd=.50315, held_positions=2,
        position_slot_limit=2, minimum_share_price_usd=5,
        entry_capacity_reasons=["entry_position_slots_full", "entry_capacity_below_minimum_price"])
    result = evidence.collect_operations_feedback(tmp_path, snapshot(), now=NOW, market_date=DAY)
    skipped = result["latest_cash_screen"]
    assert skipped["status"] == "skipped_no_entry_capacity" and skipped["matches_report_market_date"]
    assert skipped["entry_capacity_reasons"] == ["entry_position_slots_full", "entry_capacity_below_minimum_price"]
    assert skipped["entry_capacity_usd"] == .50315 and skipped["minimum_share_price_usd"] == 5
    assert skipped["held_positions"] == skipped["position_slot_limit"] == 2
    assert skipped["cash_affordable_count"] is skipped["row_reason_counts"] is None
    assert skipped["cumulative_evaluations_in_pass"] == 0
    assert "latest_cash_screen_skipped_by_entry_capacity" in result["diagnostics"]
    assert "latest_cash_screen_has_no_entry_plans" not in result["diagnostics"]


def test_daily_report_persists_the_evidence_used_by_research(tmp_path):
    health_calls = []
    web = SimpleNamespace(service=SimpleNamespace(runtime=SimpleNamespace(state_root=tmp_path), controller=SimpleNamespace()),
        account=None, positions=[], open_orders=[], trades=[], error="", health=SimpleNamespace(
            mark=lambda *args, **kwargs: health_calls.append((args, kwargs)), error=lambda *args: None))
    jobs = BackgroundJobs(web)
    feedback = evidence.collect_operations_feedback(tmp_path, snapshot(), now=NOW, market_date=DAY)
    jobs.report(DAY, feedback)
    report = json.loads((jobs.root / f"daily-{DAY}.json").read_text(encoding="utf-8"))
    assert report["operations_feedback"] == feedback
    assert "entry_capacity_below_minimum_share_price" in (jobs.root / "latest-daily.html").read_text(encoding="utf-8")
    assert health_calls == [(('daily_report',), {})]
