"""Reconcile zero-fee rows in pnl_ledger.json without silently mutating live state.

Root cause of fee=0 rows since 2026-12-08:
KIS inquire-period-trans returns dmst_frcr_fee1=0 / frcr_fee1=0 on trade day T
before T+1 settlement. pnl_core._merge_rows used dict.setdefault(), so once an
unsettled fee=0 row was written to pnl_ledger.json, later settled observations
with actual KIS fees were ignored.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .cost_model import CostAssumptions, DEFAULT_COST_ASSUMPTIONS

KST = timezone(timedelta(hours=9))


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _ymd(raw: Any) -> str:
    s = str(raw or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else s[:10]


def _tx_key(row: dict[str, Any]) -> str:
    return f"{row['date']}|{row['symbol']}|{row['side']}|{round(_float(row['qty']), 6)}|{round(_float(row['price']), 4)}"


def _walk_observations(obj: Any, txs: list[dict[str, Any]], profits: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        if "ft_ccld_unpr2" in obj and "pdno" in obj and "sll_buy_dvsn_cd" in obj:
            txs.append({
                "date": _ymd(obj.get("trad_dt")),
                "symbol": str(obj["pdno"]).strip(),
                "side": "sell" if str(obj.get("sll_buy_dvsn_cd")) == "01" else "buy",
                "qty": _float(obj.get("ccld_qty")),
                "price": _float(obj.get("ft_ccld_unpr2")),
                "fee": round(_float(obj.get("dmst_frcr_fee1")) + _float(obj.get("frcr_fee1")), 6),
                "settle_date": _ymd(obj.get("sttl_dt", "")),
            })
            return
        if "ovrs_rlzt_pfls_amt" in obj and "ovrs_pdno" in obj:
            profits.append({
                "date": _ymd(obj.get("trad_day")),
                "symbol": str(obj["ovrs_pdno"]).strip(),
                "qty": _float(obj.get("slcl_qty")),
                "sell_price": _float(obj.get("avg_sll_unpr")),
                "fee": round(_float(obj.get("stck_sll_tlex")), 6),
            })
            return
        for val in obj.values():
            _walk_observations(val, txs, profits)
    elif isinstance(obj, list):
        for val in obj:
            _walk_observations(val, txs, profits)


def merge_settled_tx_row(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Safe merge replacement for dict.setdefault in pnl_core._merge_rows.

    Updates an existing unsettled fee=0 row when a settled observation supplies
    a positive broker fee, and records fee_source='actual'.
    """
    if existing is None:
        row = dict(incoming)
        row["fee_source"] = "actual" if _float(row.get("fee")) > 0 else "unsettled_zero"
        return row, True
    old_fee = _float(existing.get("fee"))
    new_fee = _float(incoming.get("fee"))
    if old_fee <= 0 and new_fee > 0:
        updated = dict(existing)
        updated["fee"] = new_fee
        if incoming.get("settle_date"):
            updated["settle_date"] = incoming["settle_date"]
        updated["fee_source"] = "actual"
        return updated, True
    return existing, False


def reconcile_ledger_fees(
    ledger: dict[str, Any],
    observations: dict[str, Any] | None = None,
    cost_model: CostAssumptions | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (reconciled_ledger, report) without mutating input.

    Resolution priority for any tx row with fee <= 0:
    1. Matching settled KIS transaction in observations (fee_source='actual_kis_settled')
    2. Matching KIS period-profit row in ledger['profits'] or observations for sells (fee_source='actual_kis_profit')
    3. Unified CostAssumptions estimate (fee_source='estimated')
    Rows already having fee > 0 are marked fee_source='actual'.
    """
    model = cost_model or DEFAULT_COST_ASSUMPTIONS
    out = copy.deepcopy(ledger)
    obs_txs_list: list[dict[str, Any]] = []
    obs_profits_list: list[dict[str, Any]] = []
    if observations is not None:
        _walk_observations(observations, obs_txs_list, obs_profits_list)

    obs_tx_by_key = {_tx_key(r): r for r in obs_txs_list if _float(r.get("fee")) > 0}
    profit_by_key: dict[str, float] = {}
    for p in list((out.get("profits") or {}).values()) + obs_profits_list:
        pfee = _float(p.get("fee"))
        if pfee > 0:
            pk = f"{p['date']}|{p['symbol']}|sell|{round(_float(p['qty']), 6)}|{round(_float(p['sell_price']), 4)}"
            profit_by_key[pk] = pfee

    changes: list[dict[str, Any]] = []
    counts = {"already_actual": 0, "actual_kis_settled": 0, "actual_kis_profit": 0, "estimated": 0}
    txs = out.get("txs") or {}
    for key, row in sorted(txs.items()):
        fee = _float(row.get("fee"))
        if fee > 0:
            row.setdefault("fee_source", "actual")
            counts["already_actual"] += 1
            continue
        matched_tx = obs_tx_by_key.get(key)
        if matched_tx is not None:
            new_fee = _float(matched_tx["fee"])
            source = "actual_kis_settled"
        elif row.get("side") == "sell" and key in profit_by_key:
            new_fee = profit_by_key[key]
            source = "actual_kis_profit"
        else:
            notional = _float(row.get("qty")) * _float(row.get("price"))
            new_fee = model.estimate_trade_fee(str(row.get("side", "buy")), notional, _float(row.get("qty")))
            source = "estimated"
        row["fee"] = new_fee
        row["fee_source"] = source
        counts[source] += 1
        changes.append({
            "key": key,
            "date": row.get("date"),
            "symbol": row.get("symbol"),
            "side": row.get("side"),
            "old_fee": fee,
            "new_fee": new_fee,
            "fee_source": source,
        })

    report = {
        "total_txs": len(txs),
        "corrected_count": len(changes),
        "counts": counts,
        "changes": changes,
    }
    return out, report


def repair_ledger_file(
    ledger_path: Path,
    observations_path: Path | None = None,
    backup_dir: Path | None = None,
    *,
    dry_run: bool = True,
    cost_model: CostAssumptions | None = None,
) -> dict[str, Any]:
    """Repair fee=0 rows in a pnl_ledger.json file. Always backs up before writing."""
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    observations = None
    if observations_path is not None and observations_path.is_file():
        observations = json.loads(observations_path.read_text(encoding="utf-8"))
    reconciled, report = reconcile_ledger_fees(ledger, observations, cost_model=cost_model)
    report["dry_run"] = dry_run
    report["backup_path"] = None
    if not dry_run and report["corrected_count"] > 0:
        stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
        bdir = backup_dir or ledger_path.parent
        bdir.mkdir(parents=True, exist_ok=True)
        bpath = bdir / f"{ledger_path.stem}.backup-{stamp}{ledger_path.suffix}"
        shutil.copy2(ledger_path, bpath)
        tmp = ledger_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(reconciled, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, ledger_path)
        report["backup_path"] = str(bpath)
    return report
