from __future__ import annotations

import csv
import json
from pathlib import Path

from nasdaq_auto_trader.decision_journal import (
    DecisionJournalWriter,
    build_journal_rows,
    export_journal_csv,
    export_journal_jsonl,
    make_decision_id,
)


def test_decision_journal_writer_is_isolated_on_failure(tmp_path: Path) -> None:
    # Writing to a directory path fails with IsADirectoryError, but must NEVER raise
    bad_writer = DecisionJournalWriter(tmp_path)
    assert bad_writer.record({"decision_id": "abc", "symbol": "SCHB"}) is False

    good_path = tmp_path / "decision-journal.jsonl"
    writer = DecisionJournalWriter(good_path)
    assert writer.record({"decision_id": "abc", "symbol": "SCHB", "account_no": "SECRET"}) is True
    saved = json.loads(good_path.read_text(encoding="utf-8").strip())
    assert saved["decision_id"] == "abc"
    assert "account_no" not in saved


def test_build_and_export_journal_links_audit_and_reconciled_pnl(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    events = [
        {
            "event_type": "operational_decision",
            "timestamp": "2026-12-21T14:30:25+00:00",
            "payload": {
                "symbol": "SLN",
                "action": "sell",
                "score": -2.5,
                "reasons": ["stop_loss_hit"],
                "latest_price": 19.90,
            },
        },
        {
            "event_type": "automatic_order_intent",
            "timestamp": "2026-12-21T14:30:26+00:00",
            "payload": {"symbol": "SLN", "side": "sell", "signal_timestamp": "2026-12-21T14:30:00+00:00"},
        },
        {
            "event_type": "automatic_order_submitted",
            "timestamp": "2026-12-21T14:30:27+00:00",
            "payload": {
                "symbol": "SLN",
                "side": "sell",
                "signal_timestamp": "2026-12-21T14:30:00+00:00",
                "broker_submitted": True,
                "broker_order_id": "ORD-1",
                "reason": "submitted",
            },
        },
        {
            "event_type": "automatic_order_blocked",
            "timestamp": "2026-12-28T14:30:49+00:00",
            "payload": {
                "symbol": "SPYM",
                "side": "buy",
                "signal_timestamp": "2026-12-28T14:30:00+00:00",
                "reason": "automatic_order_reconciliation_required",
            },
        },
    ]
    audit.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    ledger = tmp_path / "pnl_ledger.json"
    ledger_obj = {
        "version": 1,
        "profits": {
            "2026-12-21|SLN|1.0|19.865": {
                "date": "2026-12-21",
                "symbol": "SLN",
                "qty": 1.0,
                "sell_price": 19.865,
                "fee": 0.05,
                "realized": -0.1115,
            }
        },
        "txs": {
            "2026-12-21|SLN|sell|1.0|19.865": {
                "date": "2026-12-21",
                "symbol": "SLN",
                "side": "sell",
                "qty": 1.0,
                "price": 19.865,
                "fee": 0.0,
            }
        },
        "fills": {
            "2026-12-21T14:30:27+00:00|SLN|sell|1.0|19.865": {
                "at": "2026-12-21T14:30:27+00:00",
                "symbol": "SLN",
                "side": "sell",
                "qty": 1.0,
                "price": 19.865,
            }
        },
    }
    ledger.write_text(json.dumps(ledger_obj), encoding="utf-8")

    rows = build_journal_rows(audit, ledger)
    assert len(rows) == 2

    sln = rows[0]
    assert sln["decision_id"] == make_decision_id("2026-12-21", "SLN", "sell", "2026-12-21T14:30:00+00:00")
    assert sln["order_outcome"] == "submitted"
    assert sln["fill_price"] == 19.865
    assert sln["fee_usd"] == 0.05
    assert sln["fee_source"] == "actual_kis_profit"
    assert sln["realized_pnl_usd"] == -0.1115
    assert sln["exit_reason"] == "stop_loss_hit"
    # Original pnl_ledger.json must remain untouched
    assert json.loads(ledger.read_text(encoding="utf-8"))["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee"] == 0.0

    spym = rows[1]
    assert spym["order_outcome"] == "blocked"
    assert spym["risk_verdict"] == "blocked:automatic_order_reconciliation_required"

    csv_path = tmp_path / "journal.csv"
    jsonl_path = tmp_path / "journal.jsonl"
    assert export_journal_csv(rows, csv_path) == 2
    assert export_journal_jsonl(rows, jsonl_path) == 2
    with csv_path.open("r", encoding="utf-8") as fh:
        parsed = list(csv.DictReader(fh))
    assert len(parsed) == 2 and parsed[0]["symbol"] == "SLN"
