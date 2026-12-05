from __future__ import annotations

import json
import queue
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nasdaq_auto_trader.app_ui_actions import DashboardActionsMixin
from nasdaq_auto_trader.app_ui_realized import format_details, format_headline
from nasdaq_auto_trader.realized_pnl import (
    Fill,
    FxBasis,
    FxQuote,
    broker_inquiry_range,
    calculate_realized,
    preset_range,
    shift_months,
)
from nasdaq_auto_trader.realized_pnl_inquiry import (
    history_reader_from_factory,
    read_execution_history,
)
from nasdaq_auto_trader.realized_pnl_sources import (
    fills_from_history,
    load_local_records,
    merge_fills,
)
from nasdaq_auto_trader import realized_pnl_inquiry


def _fill(day: str, symbol: str, side: str, qty: float, price: float, **kwargs) -> Fill:
    return Fill(date.fromisoformat(day), symbol, side, qty, price, **kwargs)


def test_average_cost_differs_from_fifo_and_keeps_remainder() -> None:
    report = calculate_realized(
        (
            _fill("2026-01-01", "AAPL", "buy", 1, 10, usdkrw=1300),
            _fill("2026-01-02", "AAPL", "buy", 1, 30, usdkrw=1300),
            _fill("2026-01-03", "AAPL", "sell", 1, 20, usdkrw=1300),
        ),
        start=date(2026, 1, 1),
        end=date(2026, 1, 31),
    )

    row = report.by_trade[0]
    assert report.cost_method == "average_cost"
    assert row.pnl_usd == pytest.approx(0)
    assert row.avg_buy_price == pytest.approx(20)
    assert row.quantity == pytest.approx(1)
    assert row.pnl_krw == pytest.approx(0)
    assert row.fx_basis is FxBasis.TRADE_DATE


def test_fees_taxes_and_fx_gain_are_included() -> None:
    report = calculate_realized(
        (
            _fill("2026-03-01", "AAPL", "buy", 2, 10, fee_usd=1, tax_usd=0, fee_known=True, tax_known=True, usdkrw=1000),
            _fill("2026-03-02", "AAPL", "buy", 2, 12, fee_usd=1, tax_usd=0, fee_known=True, tax_known=True, usdkrw=1100),
            _fill(
                "2026-03-03",
                "AAPL",
                "sell",
                2,
                15,
                fee_usd=0.5,
                tax_usd=0.1,
                fee_known=True,
                tax_known=True,
                usdkrw=1200,
            ),
        ),
        start=date(2026, 3, 1),
        end=date(2026, 3, 31),
    )

    row = report.by_trade[0]
    assert row.pnl_usd == pytest.approx(6.4)
    assert row.buy_amount_usd == pytest.approx(22)
    assert row.sell_amount_usd == pytest.approx(30)
    assert row.fee_usd == pytest.approx(1.5)
    assert row.tax_usd == pytest.approx(0.1)
    assert row.pnl_krw == pytest.approx(11030)
    assert row.pnl_krw != pytest.approx(row.pnl_usd * 1200)
    assert report.summary.fee_basis == "recorded"
    assert report.summary.tax_basis == "recorded"
    assert report.summary.pnl_pct_usd == pytest.approx(6.4 / 22 * 100)


def test_krw_uses_trade_date_fx_history_before_current_rate() -> None:
    history = (
        FxQuote(date(2026, 3, 1), 1300),
        FxQuote(date(2026, 3, 5), 1500),
    )
    report = calculate_realized(
        (
            _fill("2026-03-02", "QQQ", "buy", 10, 100),
            _fill("2026-03-06", "QQQ", "sell", 10, 110),
        ),
        start=date(2026, 3, 1),
        end=date(2026, 3, 31),
        fx_history=history,
        current_usdkrw=9999,
    )

    row = report.by_trade[0]
    assert row.fx_basis is FxBasis.TRADE_DATE
    assert row.pnl_usd == pytest.approx(100)
    assert row.pnl_krw == pytest.approx(1_650_000 - 1_300_000)
    assert "체결일 환율" in _note_for(report)


def test_current_rate_fallback_is_labeled_and_omits_fx_gain() -> None:
    report = calculate_realized(
        (
            _fill("2026-04-01", "MSFT", "buy", 1, 10),
            _fill("2026-04-02", "MSFT", "sell", 1, 12),
        ),
        start=date(2026, 4, 1),
        end=date(2026, 4, 2),
        current_usdkrw=1400,
    )

    row = report.by_trade[0]
    assert row.fx_basis is FxBasis.CURRENT_RATE
    assert row.pnl_krw == pytest.approx(2 * 1400)
    assert report.summary.fx_basis is FxBasis.CURRENT_RATE


def test_mixed_rates_and_missing_krw() -> None:
    mixed = calculate_realized(
        (
            _fill("2026-04-01", "MSFT", "buy", 1, 10, usdkrw=1300),
            _fill("2026-04-02", "MSFT", "sell", 1, 12),
        ),
        start=date(2026, 4, 1),
        end=date(2026, 4, 2),
        current_usdkrw=1400,
    )
    missing = calculate_realized(
        (
            _fill("2026-04-01", "MSFT", "buy", 1, 10),
            _fill("2026-04-02", "MSFT", "sell", 1, 12),
        ),
        start=date(2026, 4, 1),
        end=date(2026, 4, 2),
    )

    assert mixed.by_trade[0].fx_basis is FxBasis.MIXED
    assert mixed.by_trade[0].pnl_krw == pytest.approx(12 * 1400 - 10 * 1300)
    assert missing.by_trade[0].pnl_krw is None
    assert missing.summary.fx_basis is FxBasis.MISSING
    assert missing.summary.buy_amount_krw is None


def test_date_filter_keeps_earlier_average_cost() -> None:
    report = calculate_realized(
        (
            _fill("2026-01-01", "AAPL", "buy", 2, 10, usdkrw=1300),
            _fill("2026-01-15", "AAPL", "sell", 1, 12, usdkrw=1300),
            _fill("2026-02-02", "AAPL", "sell", 1, 14, usdkrw=1300),
        ),
        start=date(2026, 2, 1),
        end=date(2026, 2, 28),
    )

    assert len(report.by_trade) == 1
    assert report.by_trade[0].trade_date == date(2026, 2, 2)
    assert report.by_trade[0].pnl_usd == pytest.approx(4)
    assert report.by_trade[0].avg_buy_price == pytest.approx(10)
    assert report.summary.trade_count == 1


def test_oversized_sell_is_excluded_without_clearing_inventory() -> None:
    report = calculate_realized(
        (
            _fill("2026-01-01", "AAPL", "buy", 1, 10),
            _fill("2026-01-02", "AAPL", "sell", 5, 12),
            _fill("2026-01-03", "AAPL", "sell", 1, 12),
        ),
        start=date(2026, 1, 1),
        end=date(2026, 1, 31),
        current_usdkrw=1300,
    )

    assert report.summary.unmatched_sells == 1
    assert report.summary.trade_count == 1
    assert report.by_trade[0].pnl_usd == pytest.approx(2)


def test_symbol_rows_combine_partial_sells() -> None:
    report = calculate_realized(
        (
            _fill("2026-05-01", "NVDA", "buy", 4, 100, usdkrw=1300),
            _fill("2026-05-02", "NVDA", "sell", 1, 110, usdkrw=1300),
            _fill("2026-05-04", "NVDA", "sell", 1, 90, usdkrw=1300),
        ),
        start=date(2026, 5, 1),
        end=date(2026, 5, 31),
    )

    row = report.by_symbol[0]
    assert row.symbol == "NVDA"
    assert row.quantity == pytest.approx(2)
    assert row.pnl_usd == pytest.approx(0)
    assert row.date_label == "2026-05-02~2026-05-04"
    assert row.trade_count == 2
    assert report.summary.pnl_usd == pytest.approx(0)


def test_known_sell_fee_is_kept_when_the_buy_has_no_fee() -> None:
    report = calculate_realized(
        (
            _fill("2026-06-01", "SPY", "buy", 1, 50, usdkrw=1300),
            _fill("2026-06-02", "SPY", "sell", 1, 55, fee_usd=0.5, fee_known=True, usdkrw=1400),
        ),
        start=date(2026, 6, 1),
        end=date(2026, 6, 30),
    )

    row = report.by_trade[0]
    assert row.pnl_usd == pytest.approx(4.5)
    assert row.fee_usd == pytest.approx(0.5)
    assert row.fee_basis == "partial"
    assert row.fee_krw == pytest.approx(0.5 * 1400)
    assert "일부 체결만" in format_details(report.summary)


def test_absent_fees_are_not_reported_as_zero() -> None:
    report = calculate_realized(
        (
            _fill("2026-06-01", "SPY", "buy", 1, 50, usdkrw=1300),
            _fill("2026-06-02", "SPY", "sell", 1, 55, usdkrw=1300),
        ),
        start=date(2026, 6, 1),
        end=date(2026, 6, 30),
    )

    assert report.summary.fee_usd is None
    assert report.summary.fee_basis == "absent"
    assert report.summary.tax_basis == "absent"
    text = format_details(report.summary)
    assert "수수료 없음" in text
    assert "세금 없음" in text
    assert "+5.00" in format_headline(report.summary)


def test_presets_and_broker_window() -> None:
    today = date(2026, 3, 31)
    assert preset_range("오늘", today) == (today, today)
    assert preset_range("1주", today) == (date(2026, 3, 24), today)
    assert preset_range("1개월", today) == (shift_months(today, -1), today)
    assert preset_range("3개월", today) == (date(2025, 12, 31), today)
    assert preset_range("올해", today) == (date(2026, 1, 1), today)
    assert preset_range("전체", today)[0] == date(2000, 1, 1)
    assert broker_inquiry_range(date(2000, 1, 1), today)[0] == today - timedelta(days=366)
    with pytest.raises(ValueError):
        preset_range("내일", today)


def test_local_files_ccnl_rows_and_merge(tmp_path: Path) -> None:
    fills = tmp_path / "fills.jsonl"
    fills.write_text(
        "\n".join(
            (
                json.dumps(
                    {
                        "trade_date": "2026-03-01",
                        "symbol": "aapl",
                        "side": "buy",
                        "quantity": 2,
                        "price": 100,
                        "fee_usd": 0.4,
                        "usdkrw": 1350,
                        "order_id": "9",
                    }
                ),
                "{not-json",
                json.dumps({"symbol": "AAPL", "side": "none"}),
            )
        ),
        encoding="utf-8",
    )
    (tmp_path / "usdkrw.csv").write_text(
        "timestamp,usdkrw\n2026-03-01T16:00:00+00:00,1350\nbad,0\n",
        encoding="utf-8",
    )
    (tmp_path / "inquire-ccnl.jsonl").write_text(
        "\n".join(
            (
                json.dumps(_ccnl("02", "9", "2", "100", cancel=False)),
                json.dumps(_ccnl("01", "8", "2", "110", cancel=False)),
                json.dumps(_ccnl("01", "7", "2", "110", cancel=True)),
                json.dumps(_ccnl("02", "6", "0", "100", cancel=False)),
            )
        ),
        encoding="utf-8",
    )

    local, fx, warnings = load_local_records(tmp_path)
    assert fx == (FxQuote(date(2026, 3, 1), 1350),)
    assert any("fills.jsonl" in warning for warning in warnings)
    buys = [fill for fill in local if fill.side == "buy" and fill.order_id == "9"]
    assert len(buys) == 2
    assert buys[0].fee_known is True
    broker = fills_from_history(
        (
            _history("9", "AAPL", "buy", 2, 100),
            _history("9", "AAPL", "buy", 2, 100),
            _history("8", "AAPL", "sell", 2, 110),
            _history("1", "AAPL", "sell", 1, 1, original=False),
        )
    )
    assert [fill.order_id for fill in broker] == ["9", "8"]
    merged = merge_fills(local, broker)
    kept = [fill for fill in merged if fill.order_id == "9" and fill.side == "buy"]
    assert len(kept) == 1
    assert kept[0].fee_known is True
    assert kept[0].usdkrw == pytest.approx(1350)


def test_history_reader_is_read_only_and_chunked() -> None:
    calls: list[tuple[str, str]] = []

    class Reader:
        def list_order_history(self, start: str, end: str):
            calls.append((start, end))
            if start == "20260201":
                raise RuntimeError("account 12345678 leaked")
            return [{"odno": start}]

        def submit_order(self, *_args, **_kwargs):
            raise AssertionError("order endpoint")

        def cancel_order(self, *_args, **_kwargs):
            raise AssertionError("cancel endpoint")

    result = read_execution_history(Reader(), date(2026, 1, 1), date(2026, 2, 9))

    assert calls == [("20260101", "20260131"), ("20260201", "20260209")]
    assert result.rows == ({"odno": "20260101"},)
    assert result.warnings
    assert "12345678" not in " ".join(result.warnings)
    source = Path(realized_pnl_inquiry.__file__).read_text(encoding="utf-8")
    for forbidden in ("submit_order", "cancel_order", "order-rvsecncl"):
        assert forbidden not in source
    factory = Mock()
    assert history_reader_from_factory(factory) is None
    factory.assert_not_called()


def test_poll_results_renders_realized_payload_without_trading() -> None:
    app = DashboardActionsMixin()
    app._result_queue = queue.Queue()
    app._worker = object()
    app.realized_pnl_panel = Mock()
    app._take_profit_symbols = set()
    app._update_controls = Mock()
    app._append_log = Mock()
    app.root = Mock()
    payload = object()
    app._result_queue.put(("ok", "realized", payload))

    app._poll_results()

    app.realized_pnl_panel.show.assert_called_once_with(payload)
    app.root.after.assert_called_once()


def _ccnl(side: str, order_id: str, qty: str, price: str, *, cancel: bool) -> dict[str, str]:
    return {
        "pdno": "AAPL",
        "sll_buy_dvsn_cd": side,
        "ord_dt": "20260301",
        "ord_tmd": "103000",
        "ovrs_excg_cd": "NASD",
        "odno": order_id,
        "orgn_odno": "",
        "ft_ord_qty": qty or "1",
        "ft_ccld_qty": qty,
        "ft_ccld_unpr3": price,
        "rvse_cncl_dvsn": "02" if cancel else "00",
    }


def _history(order_id: str, symbol: str, side: str, qty: float, price: float, *, original: bool = True):
    return SimpleNamespace(
        order_id=order_id,
        symbol=symbol,
        side=side,
        filled_quantity=qty,
        average_fill_price=price,
        submitted_at=datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc),
        is_original_order=original,
    )


def _note_for(report) -> str:
    from nasdaq_auto_trader.app_ui_realized import _FX_NOTES

    return _FX_NOTES[report.summary.fx_basis]
