from __future__ import annotations

import json
import math
from pathlib import Path

from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.cost_model import (
    CostAssumptions,
    DEFAULT_COST_ASSUMPTIONS,
    DEFAULT_SLIPPAGE_RATE,
    FINRA_TAF_PER_SHARE_USD,
    KIS_US_ONLINE_COMMISSION_RATE,
    US_SEC_SELL_FEE_RATE,
)
from nasdaq_auto_trader.pnl_fee_reconcile import (
    merge_settled_tx_row,
    reconcile_ledger_fees,
    repair_ledger_file,
)
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.quant_risk.account_tier import ONE_WAY_FEE
from nasdaq_auto_trader.quant_risk.config import QuantRiskConfig
from nasdaq_auto_trader.quant_risk.cost_edge import round_trip_cost_pct
from nasdaq_auto_trader.strategy_config import StrategyConfig


def test_unified_cost_assumptions_across_modules() -> None:
    assert KIS_US_ONLINE_COMMISSION_RATE == 0.0025
    assert US_SEC_SELL_FEE_RATE == 0.0000206
    assert FINRA_TAF_PER_SHARE_USD == 0.000195
    assert DEFAULT_SLIPPAGE_RATE == 0.001

    assert math.isclose(DEFAULT_COST_ASSUMPTIONS.round_trip_fee_rate(), 0.0050206, rel_tol=1e-9)
    assert math.isclose(DEFAULT_COST_ASSUMPTIONS.round_trip_total_rate(), 0.0070206, rel_tol=1e-9)

    qcfg = QuantRiskConfig()
    scfg = StrategyConfig()
    tcfg = TradingSettings()
    pcfg = PocketSettings()

    assert qcfg.commission_rate == KIS_US_ONLINE_COMMISSION_RATE
    assert qcfg.sec_sell_fee_rate == US_SEC_SELL_FEE_RATE
    assert qcfg.slippage_rate == DEFAULT_SLIPPAGE_RATE
    assert scfg.etf_core_fee_rate == KIS_US_ONLINE_COMMISSION_RATE
    assert scfg.quant_risk_commission_rate == KIS_US_ONLINE_COMMISSION_RATE
    assert tcfg.quant_risk_commission_rate == KIS_US_ONLINE_COMMISSION_RATE
    assert ONE_WAY_FEE == KIS_US_ONLINE_COMMISSION_RATE
    assert math.isclose(pcfg.commission_pct, 0.25, rel_tol=1e-9)
    assert math.isclose(pcfg.sell_tax_pct, 0.00206, rel_tol=1e-9)
    assert math.isclose(pcfg.slippage_pct, 0.10, rel_tol=1e-9)

    assert math.isclose(
        round_trip_cost_pct(qcfg.commission_rate, qcfg.slippage_rate, qcfg.sec_sell_fee_rate),
        DEFAULT_COST_ASSUMPTIONS.round_trip_total_rate(),
        rel_tol=1e-9,
    )
    bt = DEFAULT_COST_ASSUMPTIONS.to_backtest_costs()
    assert math.isclose(bt.commission_pct * 2.0, DEFAULT_COST_ASSUMPTIONS.round_trip_fee_rate(), rel_tol=1e-9)
    assert math.isclose(bt.slippage_bps, 10.0, rel_tol=1e-9)


def test_estimate_trade_fee_with_sell_floor_and_optional_taf() -> None:
    model = CostAssumptions()
    # Buy $20 -> 0.25% = $0.05
    assert model.estimate_trade_fee("buy", 20.0, 1.0) == 0.05
    # Sell $20 -> 0.25% ($0.05) + SEC $0.000412 floored to $0.01 = $0.06
    assert model.estimate_trade_fee("sell", 20.0, 1.0) == 0.06
    # Large sell with FINRA TAF enabled
    taf_model = CostAssumptions(include_finra_taf=True)
    # 10,000 shares @ $100 = $1,000,000 -> comm $2500 + SEC $20.60 + TAF $1.95 = $2522.55
    assert taf_model.estimate_trade_fee("sell", 1_000_000.0, 10_000.0) == 2522.55


def test_merge_settled_tx_row_updates_unsettled_zero_fee() -> None:
    unsettled = {"date": "2026-12-21", "symbol": "SLN", "side": "sell", "qty": 1.0, "price": 19.865, "fee": 0.0}
    row1, changed1 = merge_settled_tx_row(None, unsettled)
    assert changed1 is True
    assert row1["fee"] == 0.0
    assert row1["fee_source"] == "unsettled_zero"

    settled = {"date": "2026-12-21", "symbol": "SLN", "side": "sell", "qty": 1.0, "price": 19.865, "fee": 0.05, "settle_date": "2026-12-22"}
    row2, changed2 = merge_settled_tx_row(row1, settled)
    assert changed2 is True
    assert row2["fee"] == 0.05
    assert row2["fee_source"] == "actual"

    # Already settled row is not overwritten
    row3, changed3 = merge_settled_tx_row(row2, settled)
    assert changed3 is False
    assert row3["fee"] == 0.05


def test_reconcile_ledger_fees_and_backed_up_repair(tmp_path: Path) -> None:
    ledger = {
        "version": 1,
        "profits": {
            "2026-12-16|PAYO|2.0|7.2015": {"date": "2026-12-16", "symbol": "PAYO", "qty": 2.0, "sell_price": 7.2015, "fee": 0.04},
        },
        "txs": {
            "2026-12-04|ARCC|buy|1.0|19.185": {"date": "2026-12-04", "symbol": "ARCC", "side": "buy", "qty": 1.0, "price": 19.185, "fee": 0.04},
            "2026-12-08|GNTX|buy|1.0|19.49": {"date": "2026-12-08", "symbol": "GNTX", "side": "buy", "qty": 1.0, "price": 19.49, "fee": 0.0},
            "2026-12-16|PAYO|sell|2.0|7.2015": {"date": "2026-12-16", "symbol": "PAYO", "side": "sell", "qty": 2.0, "price": 7.2015, "fee": 0.0},
            "2026-12-21|SLN|sell|1.0|19.865": {"date": "2026-12-21", "symbol": "SLN", "side": "sell", "qty": 1.0, "price": 19.865, "fee": 0.0},
        },
    }
    observations = {
        "transactions": {
            "rows": [
                {"trad_dt": "20261221", "sttl_dt": "20261222", "pdno": "SLN", "sll_buy_dvsn_cd": "01", "ccld_qty": "1", "ft_ccld_unpr2": "19.865", "dmst_frcr_fee1": "0.04", "frcr_fee1": "0.01"},
            ]
        }
    }
    reconciled, report = reconcile_ledger_fees(ledger, observations)
    # Input is never mutated
    assert ledger["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee"] == 0.0
    assert report["corrected_count"] == 3
    assert reconciled["txs"]["2026-12-04|ARCC|buy|1.0|19.185"]["fee_source"] == "actual"
    assert reconciled["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee"] == 0.05
    assert reconciled["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee_source"] == "actual_kis_settled"
    assert reconciled["txs"]["2026-12-16|PAYO|sell|2.0|7.2015"]["fee"] == 0.04
    assert reconciled["txs"]["2026-12-16|PAYO|sell|2.0|7.2015"]["fee_source"] == "actual_kis_profit"
    assert reconciled["txs"]["2026-12-08|GNTX|buy|1.0|19.49"]["fee"] == 0.05
    assert reconciled["txs"]["2026-12-08|GNTX|buy|1.0|19.49"]["fee_source"] == "estimated"

    lpath = tmp_path / "pnl_ledger.json"
    opath = tmp_path / "obs.json"
    bdir = tmp_path / "backups"
    lpath.write_text(json.dumps(ledger), encoding="utf-8")
    opath.write_text(json.dumps(observations), encoding="utf-8")

    dry = repair_ledger_file(lpath, opath, bdir, dry_run=True)
    assert dry["backup_path"] is None
    assert json.loads(lpath.read_text(encoding="utf-8"))["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee"] == 0.0

    real = repair_ledger_file(lpath, opath, bdir, dry_run=False)
    assert real["backup_path"] is not None
    assert Path(real["backup_path"]).is_file()
    assert json.loads(lpath.read_text(encoding="utf-8"))["txs"]["2026-12-21|SLN|sell|1.0|19.865"]["fee"] == 0.05
