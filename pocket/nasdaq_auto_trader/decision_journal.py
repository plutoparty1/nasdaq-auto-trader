"""Isolated, best-effort decision journal and read-only audit/P&L exporter.

Links signal/decision -> risk verdict -> order intent -> submit/reject/block ->
fill -> cost (fees + slippage vs planned price) -> exit reason under one shared
deterministic decision_id.

Safety guarantees:
- Never overwrites audit.jsonl or pnl_ledger.json.
- Runtime journal writes are completely isolated and swallow all exceptions so
  a journal failure can never interrupt the trading engine.
- Never emits account numbers, keys, or secrets.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .market_hours import EASTERN
from .pnl_fee_reconcile import reconcile_ledger_fees

UTC = timezone.utc

JOURNAL_COLUMNS: tuple[str, ...] = (
    "decision_id",
    "market_date",
    "symbol",
    "side",
    "signal_timestamp",
    "decision_at",
    "decision_action",
    "decision_score",
    "decision_reasons",
    "risk_verdict",
    "intent_at",
    "planned_price",
    "order_outcome",
    "outcome_at",
    "outcome_reason",
    "broker_order_id",
    "fill_at",
    "fill_qty",
    "fill_price",
    "fee_usd",
    "fee_source",
    "slippage_vs_plan_pct",
    "realized_pnl_usd",
    "exit_reason",
)


def make_decision_id(market_date: str, symbol: str, side: str, signal_timestamp: str) -> str:
    raw = f"{market_date}|{symbol.upper()}|{side.lower()}|{signal_timestamp}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _et_date(ts: str) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(EASTERN).date().isoformat()
    except ValueError:
        return ts[:10]


def _float_or_none(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


class DecisionJournalWriter:
    """Best-effort JSONL journal writer. Failures never raise."""

    def __init__(self, path: Path | None) -> None:
        self.path = path

    def record(self, entry: dict[str, Any]) -> bool:
        if self.path is None:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            safe = {k: v for k, v in entry.items() if "account" not in k.lower() and "secret" not in k.lower() and "key" not in k.lower()}
            safe.setdefault("recorded_at", datetime.now(UTC).isoformat())
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(safe, ensure_ascii=False, default=str) + "\n")
            return True
        except Exception:  # noqa: BLE001 - isolated best-effort
            return False


def build_journal_rows(
    audit_path: Path | None,
    pnl_ledger_path: Path | None = None,
    observations_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Build linked decision-journal rows from existing audit.jsonl + pnl_ledger.json (read-only)."""
    records: dict[str, dict[str, Any]] = {}
    latest_decisions: dict[tuple[str, str], dict[str, Any]] = {}  # (market_date, symbol) -> decision

    def ensure_row(day: str, sym: str, side: str, sig_ts: str) -> dict[str, Any]:
        did = make_decision_id(day, sym, side, sig_ts)
        row = records.get(did)
        if row is None:
            row = {col: "" for col in JOURNAL_COLUMNS}
            row["decision_id"] = did
            row["market_date"] = day
            row["symbol"] = sym.upper()
            row["side"] = side.lower()
            row["signal_timestamp"] = sig_ts
            records[did] = row
        return row

    if audit_path is not None and audit_path.is_file():
        with audit_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                kind = str(ev.get("event_type") or "")
                ts = str(ev.get("timestamp") or "")
                pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                day = _et_date(ts)

                if kind == "operational_decision":
                    sym = str(pl.get("symbol") or "").upper()
                    if sym and day:
                        latest_decisions[(day, sym)] = {"at": ts, "payload": pl}
                elif kind in {"automatic_order_intent", "automatic_order_submitted", "automatic_order_blocked"}:
                    sym = str(pl.get("symbol") or "").upper()
                    side = str(pl.get("side") or "").lower()
                    sig_ts = str(pl.get("signal_timestamp") or ts)
                    if not sym or not side:
                        continue
                    row = ensure_row(day, sym, side, sig_ts)
                    dec = latest_decisions.get((day, sym))
                    if dec and not row["decision_at"]:
                        dpl = dec["payload"]
                        row["decision_at"] = dec["at"]
                        row["decision_action"] = str(dpl.get("action") or "")
                        row["decision_score"] = dpl.get("score") if dpl.get("score") is not None else ""
                        reasons = dpl.get("reasons") or []
                        row["decision_reasons"] = ";".join(str(r) for r in reasons) if isinstance(reasons, list) else str(reasons)
                        if side == "sell" and not row["exit_reason"]:
                            row["exit_reason"] = row["decision_reasons"]
                        ece = dpl.get("entry_cost_evidence") if isinstance(dpl.get("entry_cost_evidence"), dict) else {}
                        q = ece.get("quote") if isinstance(ece.get("quote"), dict) else {}
                        planned = _float_or_none(q.get("ask") or dpl.get("latest_price"))
                        if planned is not None and not row["planned_price"]:
                            row["planned_price"] = round(planned, 6)

                    if kind == "automatic_order_intent":
                        row["intent_at"] = ts
                        if not row["risk_verdict"]:
                            row["risk_verdict"] = "approved"
                    elif kind == "automatic_order_submitted":
                        submitted = bool(pl.get("broker_submitted", True))
                        row["order_outcome"] = "submitted" if submitted else "rejected"
                        row["outcome_at"] = ts
                        row["outcome_reason"] = str(pl.get("reason") or "")
                        row["broker_order_id"] = str(pl.get("broker_order_id") or "")
                        row["risk_verdict"] = "approved"
                    elif kind == "automatic_order_blocked":
                        reason = str(pl.get("reason") or "")
                        if not row["order_outcome"] or row["order_outcome"] == "blocked":
                            row["order_outcome"] = "blocked"
                            row["outcome_at"] = ts
                            row["outcome_reason"] = reason
                        if not row["risk_verdict"] or row["risk_verdict"] == "approved":
                            row["risk_verdict"] = f"blocked:{reason}" if reason else "blocked"

    # Link reconciled P&L ledger fills, fees, and realized P&L (read-only)
    if pnl_ledger_path is not None and pnl_ledger_path.is_file():
        raw_ledger = json.loads(pnl_ledger_path.read_text(encoding="utf-8"))
        observations = None
        if observations_path is not None and observations_path.is_file():
            observations = json.loads(observations_path.read_text(encoding="utf-8"))
        ledger, _ = reconcile_ledger_fees(raw_ledger, observations)

        tx_by_day_sym_side: dict[tuple[str, str, str], dict[str, Any]] = {}
        for tx in (ledger.get("txs") or {}).values():
            k = (str(tx.get("date") or ""), str(tx.get("symbol") or "").upper(), str(tx.get("side") or "").lower())
            tx_by_day_sym_side[k] = tx

        profit_by_day_sym: dict[tuple[str, str], dict[str, Any]] = {}
        for pr in (ledger.get("profits") or {}).values():
            k = (str(pr.get("date") or ""), str(pr.get("symbol") or "").upper())
            profit_by_day_sym[k] = pr

        fill_by_day_sym_side: dict[tuple[str, str, str], dict[str, Any]] = {}
        for fl in (ledger.get("fills") or {}).values():
            k = (_et_date(str(fl.get("at") or "")), str(fl.get("symbol") or "").upper(), str(fl.get("side") or "").lower())
            fill_by_day_sym_side[k] = fl

        for row in records.values():
            if row["order_outcome"] != "submitted":
                continue
            k = (row["market_date"], row["symbol"], row["side"])
            tx = tx_by_day_sym_side.get(k)
            fl = fill_by_day_sym_side.get(k)
            if fl:
                row["fill_at"] = str(fl.get("at") or "")
                row["fill_qty"] = fl.get("qty", "")
                row["fill_price"] = fl.get("price", "")
            if tx:
                if not row["fill_qty"]:
                    row["fill_qty"] = tx.get("qty", "")
                if not row["fill_price"]:
                    row["fill_price"] = tx.get("price", "")
                row["fee_usd"] = round(float(tx.get("fee") or 0.0), 6)
                row["fee_source"] = str(tx.get("fee_source") or "actual")
            if row["side"] == "sell":
                pr = profit_by_day_sym.get((row["market_date"], row["symbol"]))
                if pr:
                    row["realized_pnl_usd"] = round(float(pr.get("realized") or 0.0), 6)
                    if not row["fee_usd"] and pr.get("fee"):
                        row["fee_usd"] = round(float(pr["fee"]), 6)
                        row["fee_source"] = "actual_kis_profit"
            planned = _float_or_none(row["planned_price"])
            filled = _float_or_none(row["fill_price"])
            if planned and filled and planned > 0:
                adverse = (filled - planned) / planned if row["side"] == "buy" else (planned - filled) / planned
                row["slippage_vs_plan_pct"] = round(adverse * 100.0, 4)

    return sorted(records.values(), key=lambda r: (r["market_date"], r["outcome_at"] or r["intent_at"] or r["signal_timestamp"], r["symbol"]))


def export_journal_jsonl(rows: list[dict[str, Any]], output_path: Path) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(output_path)
    return len(rows)


def export_journal_csv(rows: list[dict[str, Any]], output_path: Path) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(JOURNAL_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    tmp.replace(output_path)
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export linked Nasdaq Pocket decision journal (read-only).")
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--pnl-ledger", type=Path, default=None)
    parser.add_argument("--observations", type=Path, default=None)
    parser.add_argument("--out-csv", type=Path, default=None)
    parser.add_argument("--out-jsonl", type=Path, default=None)
    args = parser.parse_args()
    rows = build_journal_rows(args.audit, args.pnl_ledger, args.observations)
    if args.out_csv:
        export_journal_csv(rows, args.out_csv)
    if args.out_jsonl:
        export_journal_jsonl(rows, args.out_jsonl)
    print(json.dumps({"rows": len(rows), "submitted": sum(1 for r in rows if r["order_outcome"] == "submitted"), "blocked": sum(1 for r in rows if r["order_outcome"] == "blocked")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
