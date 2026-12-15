from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from nasdaq_auto_trader.performance_insights import (
    SCHEMA,
    InsightError,
    classify_exit,
    ledger_is_stale,
    pair_fills,
    parse_ledger,
    performance_document,
    summarize_round_trips,
)

# Figures copied from the 2026-12-11 diagnosis so the calculator is checked
# against a real ledger shape. They are fixture input, not dashboard defaults.
DIAGNOSIS = [
    ("2026-09-23", "CMCSA", 1, -0.0746, 0.11, -0.1846, -252, [], None, None),
    ("2026-09-24", "CMCSA", 1, -0.1746, 0.11, -0.2846, -390, [], None, None),
    ("2026-09-25", "KDP", 1, 0.105, 0.15, -0.045, -61, [], None, None),
    ("2026-10-12", "CMCSA", 1, 0.0, 0.11, -0.11, -147, [], None, None),
    ("2026-10-20", "APAC", 1, -0.03, 0.05, -0.08, -106, ["atr_stop_loss"], 0, 0.42),
    ("2026-10-23", "WHF", 1, 0.41, 0.02, 0.39, 517, ["trailing_profit_protection"], 3, None),
    ("2026-11-04", "CFFN", 1, 0.32, 0.03, 0.29, 388, ["trailing_profit_protection"], 8, None),
    ("2026-11-17", "AGNC", 3, -1.515, 0.07, -1.585, -2118, ["fixed_stop_loss"], 6, 0.973),
    ("2026-11-17", "ANGO", 2, -0.8828, 0.06, -0.9428, -1260, ["fixed_stop_loss"], 6, 0.93),
    ("2026-11-19", "AOUT", 1, -0.6505, 0.09, -0.7405, -984, ["fixed_stop_loss"], 0, 0.766),
    ("2026-11-19", "ASLE", 5, -0.75, 0.13, -0.88, -1169, ["fixed_stop_loss"], 0, 1.004),
    ("2026-11-20", "JVA", 1, -0.1498, 0.03, -0.1798, -241, ["fixed_stop_loss"], 0, 0.261),
    ("2026-11-25", "AXIN", 1, 0.035, 0.03, 0.005, 7, ["below_long_regime", "sma_downtrend", "macd_negative"], 35, None),
    ("2026-11-27", "WEN", 3, 0.57, 0.07, 0.5, 667, ["trailing_profit_protection"], 4, None),
    ("2026-12-02", "WEN", 3, 1.38, 0.08, 1.3, 1726, ["fixed_take_profit"], 1, None),
    ("2026-12-04", "AACI", 3, 0.0699, 0.08, -0.0101, -13, ["rsi_overbought", "bollinger_overextension"], 29, None),
    ("2026-12-04", "HLMN", 1, 0.1242, 0.03, 0.0942, 124, ["trailing_profit_protection"], 4, None),
    ("2026-12-08", "ARCC", 1, -0.425, 0.05, -0.475, -627, ["below_long_regime", "sma_downtrend"], 4, None),
    ("2026-12-10", "GNTX", 1, 0.22, 0.05, 0.17, 224, ["trailing_profit_protection"], 2, None),
    ("2026-12-10", "XERS", 1, -0.57, 0.09, -0.66, -871, ["fixed_stop_loss"], 0, 0.746),
]


SIGNALS = {
    ("2026-10-20", "APAC"): ["long_regime_up", "sma_trend", "ema_trend", "momentum_positive"],
    ("2026-10-23", "WHF"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "momentum_positive", "volume_confirmation"],
    ("2026-11-04", "CFFN"): ["long_regime_up", "macd_positive", "rsi_trend", "volume_confirmation"],
    ("2026-11-17", "AGNC"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend"],
    ("2026-11-17", "ANGO"): ["long_regime_up", "sma_trend", "macd_positive", "rsi_trend"],
    ("2026-11-19", "AOUT"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "momentum_positive", "donchian_breakout"],
    ("2026-11-19", "ASLE"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend"],
    ("2026-11-20", "JVA"): ["long_regime_up", "sma_trend", "ema_trend", "rsi_trend", "momentum_positive"],
    ("2026-11-25", "AXIN"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "momentum_positive"],
    ("2026-11-27", "WEN"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive"],
    ("2026-12-02", "WEN"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "momentum_positive", "donchian_breakout", "volume_confirmation"],
    ("2026-12-04", "AACI"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "momentum_positive"],
    ("2026-12-04", "HLMN"): ["long_regime_up", "ema_trend", "rsi_trend", "momentum_positive"],
    ("2026-12-08", "ARCC"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend"],
    ("2026-12-10", "GNTX"): ["long_regime_up", "sma_trend", "ema_trend", "macd_positive", "rsi_trend", "volume_confirmation"],
    ("2026-12-10", "XERS"): ["long_regime_up", "sma_trend", "ema_trend", "momentum_positive"],
}


def trades():
    rows = []
    for exit_date, symbol, qty, gross, fee, net, krw, reasons, hold, planned in DIAGNOSIS:
        rows.append({
            "symbol": symbol,
            "exit_date": exit_date,
            "qty": qty,
            "gross_pnl_usd": gross,
            "fee_usd": fee,
            "net_pnl_usd": net,
            "net_pnl_krw": krw,
            "exit_reasons": reasons,
            "entry_signals": SIGNALS.get((exit_date, symbol), []),
            "hold_days": hold,
            "planned_loss_usd": planned,
        })
    return rows


def board():
    return summarize_round_trips(
        trades(),
        positions=[{"symbol": "SPYM", "pnl": 1.25}, {"symbol": "QQQ", "pnl": -0.4}],
        positions_known=True,
        fx_krw=1400,
        source="ledger",
        checked_at=datetime(2026, 12, 11, 3, 51, tzinfo=UTC),
        now=datetime(2026, 12, 11, 4, tzinfo=UTC),
    )


def test_diagnosis_ledger_matches_published_headline():
    result = board()
    assert result["status"] == "ok"
    assert result["count"] == 20
    assert result["period_from"] == "2026-09-23"
    assert result["period_to"] == "2026-12-10"
    assert result["wins"] == 7
    assert result["losses"] == 13
    assert result["scratches"] == 0
    assert result["win_rate_pct"] == 35.0
    assert result["fees_usd"] == 1.44
    assert result["avg_fee_usd"] == pytest.approx(0.072)
    assert result["realized_usd"] == pytest.approx(-3.4282, abs=0.0001)
    assert result["gross_usd"] == pytest.approx(-1.9882, abs=0.0001)
    assert result["fee_share_of_abs_net_pct"] == pytest.approx(42.0, abs=0.05)
    assert result["fee_share_of_abs_gross_pct"] == pytest.approx(72.4, abs=0.05)
    assert result["realized_krw"] == -4586
    assert result["krw_basis"] == "per_trade"
    assert result["avg_win_usd"] == pytest.approx(0.3927, abs=0.001)
    assert result["avg_loss_usd"] == pytest.approx(-0.4752, abs=0.001)
    assert result["avg_win_krw"] == 522
    assert result["avg_loss_krw"] == -634
    assert result["expectancy_usd"] == pytest.approx(-0.1714, abs=0.001)
    assert result["expectancy_krw"] == -229
    assert result["median_usd"] == pytest.approx(-0.095, abs=0.0001)
    assert result["median_krw"] == -127
    assert result["profit_factor"] == pytest.approx(0.45)
    assert result["gross_win_usd"] == pytest.approx(2.7492, abs=0.0001)
    assert result["gross_loss_usd"] == pytest.approx(-6.1774, abs=0.0001)
    assert result["loss_fees_usd"] == pytest.approx(1.13, abs=0.0001)
    assert result["loss_fee_share_pct"] == pytest.approx(78.5, abs=0.05)
    loss_fee = next(note for note in result["callouts"] if note["code"] == "loss_fee_share")
    assert "손실 거래의 수수료" in loss_fee["text"]
    assert result["unrealized_usd"] == pytest.approx(0.85, abs=0.0001)
    assert result["unrealized_krw"] == 1190
    assert result["unrealized_status"] == "known"
    assert result["pnl_basis"] == "net"
    assert {note["code"] for note in result["callouts"]} >= {
        "fee_share_of_loss", "stops_all_losses", "trailing_all_wins", "same_day_all_losses",         "worst_month", "best_symbol",
    }
    best = next(note for note in result["callouts"] if note["code"] == "best_symbol")
    assert best["text"].startswith("WEN")
    worst_symbol = next(note for note in result["callouts"] if note["code"] == "worst_symbol")
    assert worst_symbol["text"].startswith("AGNC")
    best_signal = next(note for note in result["callouts"] if note["code"] == "best_signal")
    assert "volume_confirmation" in best_signal["text"]
    assert [note["code"] for note in result["callouts"][:4]] == [
        "fee_share_of_loss", "stops_all_losses", "trailing_all_wins", "same_day_all_losses",
    ]
    exceeded = next(note for note in result["callouts"] if note["code"] == "stops_exceed_net_loss")
    assert "다른 청산이 손절 합계의" in exceeded["text"]
    assert exceeded["text"].endswith("를 메웠습니다.")
    worst = next(note for note in result["callouts"] if note["code"] == "worst_month")
    assert "2026-11" in worst["text"]


def test_stop_and_trailing_groups_follow_exit_reasons():
    result = board()
    assert result["stops"]["count"] == 7
    assert result["stops"]["all_losses"] is True
    assert result["stops"]["wins"] == 0
    assert result["stops"]["net_usd"] == pytest.approx(-5.0681, abs=0.001)
    assert result["stops"]["fee_usd"] == 0.52
    assert result["stops"]["fee_share_of_abs_net_pct"] == 10.3
    assert result["stops"]["sample_limited"] is True
    assert [row["symbol"] for row in result["stops"]["trades"][:2]] == ["XERS", "JVA"]
    xers = result["stops"]["trades"][0]
    assert xers["actual_over_planned"] == pytest.approx(0.66 / 0.746, abs=0.01)
    assert xers["net_krw"] == -871
    assert result["stops"]["compared_with_plan"] == 7
    assert result["stops"]["worse_than_plan"] == 2
    assert result["stops"]["mean_actual_over_planned"] == pytest.approx(0.89, abs=0.02)
    assert any(note["code"] == "stop_versus_plan" for note in result["callouts"])
    assert result["trailing"]["count"] == 5
    assert result["trailing"]["all_wins"] is True
    assert result["trailing"]["net_usd"] == pytest.approx(1.4442, abs=0.001)
    assert result["trailing"]["fee_usd"] == 0.2
    assert result["trailing"]["fee_share_of_abs_net_pct"] == 13.8
    groups = {row["key"]: row for row in result["exit_groups"]}
    assert groups["take_profit"]["count"] == 1
    assert groups["unknown"]["count"] == 4
    assert groups["signal"]["wins"] == 1
    same_day = next(row for row in result["hold_groups"] if row["key"] == "same_day")
    assert same_day["count"] == 5
    assert same_day["losses"] == 5


def test_month_and_symbol_breakdowns_follow_the_ledger():
    result = board()
    months = {row["key"]: row for row in result["months"]}
    assert list(months) == ["2026-09", "2026-10", "2026-11", "2026-12"]
    assert months["2026-11"]["count"] == 8
    assert months["2026-11"]["net_usd"] == pytest.approx(-3.5331, abs=0.001)
    assert months["2026-11"]["fees_usd"] == pytest.approx(0.51, abs=0.001)
    assert months["2026-09"]["net_krw"] == -703
    assert months["2026-09"]["win_rate_pct"] == 0.0
    symbols = {row["key"]: row for row in result["symbols"]}
    assert symbols["WEN"]["net_usd"] == pytest.approx(1.8, abs=0.001)
    assert symbols["AGNC"]["net_usd"] == pytest.approx(-1.585, abs=0.001)
    nets = [row["net_usd"] for row in result["symbols"]]
    assert nets == sorted(nets)
    holds = {row["key"]: row for row in result["hold_groups"]}
    assert holds["same_day"]["count"] == 5
    assert holds["same_day"]["net_krw"] == -3371
    assert holds["d1_3"]["wins"] == 3


def test_entry_signal_rows_overlap_and_match_the_diagnosis():
    result = board()
    signals = {row["key"]: row for row in result["entry_signals"]}
    assert signals["long_regime_up"]["count"] == 16
    assert signals["long_regime_up"]["wins"] == 7
    assert signals["long_regime_up"]["losses"] == 9
    assert signals["long_regime_up"]["net_usd"] == pytest.approx(-2.804, abs=0.001)
    assert signals["volume_confirmation"]["count"] == 4
    assert signals["volume_confirmation"]["wins"] == 4
    assert signals["volume_confirmation"]["net_usd"] == pytest.approx(2.15, abs=0.001)
    assert sum(row["count"] for row in result["entry_signals"]) > result["count"]
    combos = {row["key"]: row for row in result["entry_combinations"]}
    exact = combos["ema_trend,long_regime_up,macd_positive,rsi_trend,sma_trend"]
    assert exact["count"] == 3
    assert exact["losses"] == 3
    assert exact["net_usd"] == pytest.approx(-2.94, abs=0.001)


def test_entry_scores_are_bucketed_only_when_the_ledger_has_them():
    assert board()["entry_scores"] == []
    rows = [
        {"symbol": "AAA", "gross_pnl_usd": 1, "fee_usd": 0, "net_pnl_usd": 1, "entry_score": 9},
        {"symbol": "BBB", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1, "entry_score": 6},
        {"symbol": "CCC", "gross_pnl_usd": 2, "fee_usd": 0, "net_pnl_usd": 2, "entry_score": 7},
    ]
    result = summarize_round_trips(rows, source="ledger", positions_known=True, positions=[])
    groups = {row["key"]: row for row in result["entry_scores"]}
    assert groups["s9_plus"]["count"] == 1 and groups["s9_plus"]["wins"] == 1
    assert groups["s5_6"]["losses"] == 1
    assert groups["s7_8"]["count"] == 1
    assert groups["unknown"]["count"] == 0
    with pytest.raises(InsightError) as caught:
        summarize_round_trips([{**rows[0], "entry_score": 101}], source="ledger", positions_known=False)
    assert caught.value.code == "entry_score"


def test_ledger_file_round_trip_keeps_signals_scores_and_notional(tmp_path):
    rows = trades()
    rows[4]["entry_score"] = 8
    rows[4]["notional_usd"] = 40
    checked = datetime.now(UTC).isoformat()
    (tmp_path / "pnl_ledger.json").write_text(json.dumps({
        "schema": SCHEMA, "checked_at": checked, "trades": rows,
    }), encoding="utf-8")
    body = performance_document([tmp_path], positions_known=False, now=datetime.now(UTC))
    assert body["status"] == "ok"
    assert body["schema"] == SCHEMA
    assert body["count"] == 20
    assert body["fee_rate_of_notional_pct"] is None
    assert any(row["count"] for row in body["entry_scores"])
    assert any(row["key"] == "s7_8" and row["count"] >= 1 for row in body["entry_scores"])
    assert body["entry_combinations"]
    rated = [dict(rows[4])]
    (tmp_path / "pnl_ledger.json").write_text(json.dumps({
        "schema": SCHEMA, "checked_at": checked, "trades": rated,
    }), encoding="utf-8")
    one = performance_document([tmp_path], positions_known=False, now=datetime.now(UTC))
    assert one["fee_rate_of_notional_pct"] == 0.1


def test_fees_larger_than_the_loss_are_called_out():
    result = summarize_round_trips([{
        "symbol": "WEN", "gross_pnl_usd": 1, "fee_usd": 2, "net_pnl_usd": -1,
    }], source="ledger", positions_known=True, positions=[])
    note = next(item for item in result["callouts"] if item["code"] == "fees_exceed_loss")
    assert "순손실 절대값보다 큽니다" in note["text"]
    assert [item["code"] for item in board()["callouts"][:4]] == [
        "fee_share_of_loss", "stops_all_losses", "trailing_all_wins", "same_day_all_losses",
    ]


def test_zero_net_has_no_fee_share_percent():
    result = summarize_round_trips([{
        "symbol": "WEN", "gross_pnl_usd": 0.2, "fee_usd": 0.2, "net_pnl_usd": 0,
    }], source="ledger", positions_known=True, positions=[])
    assert result["scratches"] == 1
    assert result["wins"] == 0
    assert result["win_rate_pct"] == 0
    assert result["fee_share_of_abs_net_pct"] is None


def test_fee_share_of_a_gain_is_not_described_as_a_share_of_a_loss():
    result = summarize_round_trips([{
        "symbol": "WEN", "gross_pnl_usd": 2, "fee_usd": 0.5, "net_pnl_usd": 1.5,
    }], source="ledger", positions_known=True, positions=[])
    assert result["fee_share_of_abs_net_pct"] == pytest.approx(33.3, abs=0.05)
    assert result["median_usd"] == pytest.approx(1.5)
    assert all(note["code"] != "fee_share_of_loss" for note in result["callouts"])
    assert "share_of_abs_net_pct" not in result["extremes"]["worst"]
    assert result["profit_factor"] is None
    assert result["loss_fee_share_pct"] == 0.0
    assert all(note["code"] != "loss_fee_share" for note in result["callouts"])
    assert all(note["code"] != "worst_trade" for note in result["callouts"])


def test_fee_rate_needs_a_positive_notional_on_every_trade():
    row = {"symbol": "WEN", "gross_pnl_usd": 1.2, "fee_usd": 0.2, "net_pnl_usd": 1, "notional_usd": 100}
    rated = summarize_round_trips([row], source="ledger", positions_known=True, positions=[])
    assert rated["fee_rate_of_notional_pct"] == pytest.approx(0.2)
    plain = dict(row)
    plain.pop("notional_usd")
    assert summarize_round_trips([plain], source="ledger", positions_known=True, positions=[])["fee_rate_of_notional_pct"] is None
    assert board()["fee_rate_of_notional_pct"] is None


def test_classify_exit_priority():
    assert classify_exit(["fixed_stop_loss"]) == "stop"
    assert classify_exit(["atr_stop_loss", "sma_downtrend"]) == "stop"
    assert classify_exit(["trailing_profit_protection"]) == "trailing"
    assert classify_exit(["fixed_take_profit"]) == "take_profit"
    assert classify_exit(["below_long_regime"]) == "signal"
    assert classify_exit([]) == "unknown"


def test_extremes_name_the_single_best_and_worst_closed_trades():
    result = board()
    best = result["extremes"]["best"]
    worst = result["extremes"]["worst"]
    assert best["symbol"] == "WEN"
    assert best["exit_date"] == "2026-12-02"
    assert best["exit_class"] == "take_profit"
    assert best["exit_label"] == "익절"
    assert best["net_usd"] == pytest.approx(1.3)
    assert best["net_krw"] == 1726
    assert worst["symbol"] == "AGNC"
    assert worst["exit_date"] == "2026-11-17"
    assert worst["exit_class"] == "stop"
    assert worst["net_usd"] == pytest.approx(-1.585)
    assert worst["net_krw"] == -2118
    assert worst["share_of_abs_net_pct"] == pytest.approx(46.2, abs=0.05)
    assert "share_of_abs_net_pct" not in best
    note = next(item for item in result["callouts"] if item["code"] == "worst_trade")
    assert note["text"].startswith("AGNC 한 건(2026-11-17)")
    tied = summarize_round_trips([
        {"symbol": "BBB", "exit_date": "2026-12-01", "gross_pnl_usd": 1, "fee_usd": 0, "net_pnl_usd": 1},
        {"symbol": "AAA", "exit_date": "2026-12-02", "gross_pnl_usd": 1, "fee_usd": 0, "net_pnl_usd": 1},
    ], source="ledger")
    assert tied["extremes"]["best"]["symbol"] == "AAA"
    assert tied["extremes"]["worst"]["symbol"] == "BBB"


def test_longest_losing_streak_keeps_the_later_run_and_a_scratch_breaks_it():
    result = board()
    assert result["losing_streak"] == {"count": 5, "from": "2026-11-17", "to": "2026-11-20"}
    note = next(item for item in result["callouts"] if item["code"] == "longest_losing_streak")
    assert "5건(2026-11-17~2026-11-20)" in note["text"]
    rows = [
        {"symbol": "AAA", "exit_date": "2026-01-01", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
        {"symbol": "BBB", "exit_date": "2026-01-02", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
        {"symbol": "CCC", "exit_date": "2026-01-03", "gross_pnl_usd": 1, "fee_usd": 0, "net_pnl_usd": 1},
        {"symbol": "DDD", "exit_date": "2026-01-04", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
        {"symbol": "EEE", "exit_date": "2026-01-05", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
    ]
    later = summarize_round_trips(rows, source="ledger")
    assert later["losing_streak"] == {"count": 2, "from": "2026-01-04", "to": "2026-01-05"}
    assert all(item["code"] != "longest_losing_streak" for item in later["callouts"])
    scratched = summarize_round_trips([
        {"symbol": "AAA", "exit_date": "2026-02-01", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
        {"symbol": "BBB", "exit_date": "2026-02-02", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
        {"symbol": "CCC", "exit_date": "2026-02-03", "gross_pnl_usd": 0, "fee_usd": 0, "net_pnl_usd": 0},
        {"symbol": "DDD", "exit_date": "2026-02-04", "gross_pnl_usd": -1, "fee_usd": 0, "net_pnl_usd": -1},
    ], source="ledger")
    assert scratched["losing_streak"] == {"count": 2, "from": "2026-02-01", "to": "2026-02-02"}


def test_average_hold_skips_trades_without_a_hold_day():
    result = board()
    assert result["win_hold"] == {"count": 7, "days": 8.1}
    assert result["loss_hold"]["count"] == 9
    assert result["loss_hold"]["days"] == pytest.approx(5.0)


def test_empty_ledger_does_not_invent_zero_pnl():
    result = summarize_round_trips([], positions_known=False, fx_krw=1400)
    assert result["status"] == "empty"
    assert result["realized_usd"] is None
    assert result["win_rate_pct"] is None
    assert result["fees_usd"] is None
    assert result["unrealized_usd"] is None
    assert result["unrealized_status"] == "unavailable"
    flat = summarize_round_trips([], positions=[], positions_known=True, fx_krw=1300)
    assert flat["unrealized_usd"] == 0
    assert flat["unrealized_status"] == "flat"
    assert flat["realized_usd"] is None
    assert flat["extremes"] == {"best": None, "worst": None}
    assert flat["losing_streak"] is None


def test_fallback_fx_is_labeled_and_not_used_when_per_trade_krw_exists():
    rows = [{
        "symbol": "WEN", "exit_date": "2026-12-02", "qty": 1,
        "gross_pnl_usd": 1.2, "fee_usd": 0.2, "net_pnl_usd": 1.0,
    }]
    result = summarize_round_trips(rows, positions_known=True, positions=[], fx_krw=1400, source="ledger")
    assert result["realized_krw"] == 1400
    assert result["krw_basis"] == "fallback_fx"
    assert result["fees_krw"] == 280
    assert result["sample_limited"] is True
    assert result["callouts"][0]["code"] == "small_sample"


def test_inconsistent_fee_identity_is_rejected():
    payload = {"schema": SCHEMA, "checked_at": "2026-12-11T00:00:00+00:00", "trades": [{
        "symbol": "WEN", "exit_date": "2026-12-02", "gross_pnl_usd": 1, "fee_usd": 0.1, "net_pnl_usd": 0.5,
    }]}
    with pytest.raises(InsightError) as caught:
        parse_ledger(payload)
    assert caught.value.code == "pnl_identity"


@pytest.mark.parametrize("payload", [
    {"schema": "other", "trades": []},
    {"schema": SCHEMA, "trades": {}},
    {"schema": SCHEMA, "checked_at": "2026-12-11", "trades": []},
    {"schema": SCHEMA, "trades": [{"symbol": "nope space", "gross_pnl_usd": 1, "fee_usd": 0, "net_pnl_usd": 1}]},
    {"schema": SCHEMA, "trades": [{"symbol": "WEN", "gross_pnl_usd": 1, "fee_usd": -0.1, "net_pnl_usd": 1.1}]},
])
def test_ledger_schema_rejects_bad_rows(payload):
    with pytest.raises(InsightError):
        parse_ledger(payload)


def test_pair_fills_is_fifo_and_does_not_invent_fees_or_reasons(tmp_path):
    fills = [
        {"at": "2026-12-01T15:00:00+00:00", "symbol": "wen", "side": "buy", "qty": 2, "price": 10},
        {"at": "2026-12-01T15:05:00+00:00", "symbol": "WEN", "side": "buy", "qty": 1, "price": 12},
        {"at": "2026-12-02T15:00:00+00:00", "symbol": "WEN", "side": "sell", "qty": 2, "price": 11},
        {"at": "2026-12-02T16:00:00+00:00", "symbol": "WEN", "side": "sell", "qty": 5, "price": 11},
    ]
    closed, remainder = pair_fills(fills)
    assert len(closed) == 2
    assert remainder["open_buy_qty"] == 0
    assert remainder["unmatched_sell_qty"] == 4
    held = pair_fills([
        {"at": "2026-12-01T15:00:00+00:00", "symbol": "WEN", "side": "buy", "qty": 3, "price": 10},
        {"at": "2026-12-02T15:00:00+00:00", "symbol": "WEN", "side": "sell", "qty": 1, "price": 11},
    ])
    assert held[1]["open_buy_qty"] == 2
    assert held[1]["unmatched_sell_qty"] == 0
    assert closed[0]["gross_pnl_usd"] == pytest.approx(2.0)
    assert closed[1]["gross_pnl_usd"] == pytest.approx(-1.0)
    assert closed[0]["fee_usd"] is None
    assert closed[0]["exit_reasons"] == []
    result = summarize_round_trips(closed, source="fills", positions_known=False)
    assert result["schema"] is None
    assert result["pnl_basis"] == "gross_before_fees"
    assert result["fees_known"] is False
    assert result["realized_usd"] is None
    assert result["gross_usd"] == pytest.approx(1.0)
    assert result["win_rate_pct"] == 50.0
    assert result["fee_share_of_abs_net_pct"] is None
    assert "수수료 전" in result["message"]
    named = performance_document([tmp_path], fills=fills, positions_known=False)
    assert named["unmatched_sell_qty"] == 4
    assert "맞추지 못한 매도 4" in named["message"]
    assert "완결로 세지 않은 수량" in named["message"]


def test_a_future_or_missing_check_time_is_stale():
    now = datetime(2026, 12, 15, 10, tzinfo=UTC)
    assert ledger_is_stale(None, now) is True
    assert ledger_is_stale(now + timedelta(minutes=5), now) is True
    assert ledger_is_stale(now - timedelta(hours=23), now) is False
    assert ledger_is_stale(now - timedelta(hours=25), now) is True


def test_stale_flag_follows_the_caller_clock_hint():
    fresh = summarize_round_trips(
        trades()[:1], source="ledger", positions_known=True, positions=[],
        checked_at=datetime.now(UTC), realized_stale=False,
    )
    assert fresh["stale"] is False
    old = summarize_round_trips(
        trades()[:1], source="ledger", positions_known=True, positions=[],
        checked_at=datetime.now(UTC) - timedelta(days=3), realized_stale=True,
    )
    assert old["realized_stale"] is True
    assert old["stale"] is True
