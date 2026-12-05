from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from nasdaq_auto_trader.app_ui_realized import LOSS_COLOR, METHOD_TEXT, PROFIT_COLOR, RealizedPnlPanel


def _root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"tkinter display unavailable: {exc}")
    root.withdraw()
    return root


def _write_sample(directory: Path) -> None:
    rows = (
        {
            "trade_date": "2026-03-01",
            "symbol": "AAPL",
            "side": "buy",
            "quantity": 10,
            "price": 100,
            "usdkrw": 1300,
        },
        {
            "trade_date": "2026-03-04",
            "symbol": "AAPL",
            "side": "sell",
            "quantity": 4,
            "price": 110,
            "usdkrw": 1400,
        },
        {
            "trade_date": "2026-03-02",
            "symbol": "MSFT",
            "side": "buy",
            "quantity": 2,
            "price": 50,
            "usdkrw": 1300,
        },
        {
            "trade_date": "2026-03-06",
            "symbol": "MSFT",
            "side": "sell",
            "quantity": 2,
            "price": 40,
            "usdkrw": 1300,
        },
    )
    (directory / "fills.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )


def test_realized_tab_shows_amounts_percentages_and_korean_colors(tmp_path: Path) -> None:
    tk = pytest.importorskip("tkinter")
    ttk = pytest.importorskip("tkinter.ttk")
    _write_sample(tmp_path)
    root = _root()
    try:
        panel = RealizedPnlPanel(
            root,
            tk,
            ttk,
            record_dir=tmp_path,
            clock=lambda: date(2026, 3, 10),
        )
        panel.start_var.set("2026-03-01")
        panel.end_var.set("2026-03-10")
        panel.reload_local()
        root.update_idletasks()

        assert "환차손익" in panel.method_label.cget("text")
        assert panel.method_label.cget("text") == METHOD_TEXT
        assert "+20.00" in panel.headline_var.get()
        assert "+70,000원" in panel.headline_var.get()
        assert "매수금액" in panel.detail_var.get()
        assert "수수료 없음" in panel.detail_var.get()
        assert "체결일 환율" in panel.note_var.get()
        children = panel.tree.get_children()
        assert len(children) == 2
        first, second = (panel.tree.item(item, "values") for item in children)
        assert first[1] == "MSFT"
        assert second[1] == "AAPL"
        assert panel.tree.item(children[0], "tags") == ("loss",)
        assert panel.tree.item(children[1], "tags") == ("profit",)
        assert panel.tree.tag_configure("profit")["foreground"] == PROFIT_COLOR
        assert panel.tree.tag_configure("loss")["foreground"] == LOSS_COLOR
        assert panel.headline_label.cget("fg") == PROFIT_COLOR

        panel.sort_by("symbol")
        ordered = [panel.tree.item(item, "values")[1] for item in panel.tree.get_children()]
        assert ordered == ["AAPL", "MSFT"]
        panel.view_var.set("trade")
        panel._render_current()
        assert len(panel.tree.get_children()) == 2

        panel.preset_buttons["올해"].invoke()
        assert panel.start_var.get() == "2026-01-01"
        assert panel.end_var.get() == "2026-03-10"
    finally:
        root.destroy()


def test_invalid_range_does_not_query(tmp_path: Path) -> None:
    tk = pytest.importorskip("tkinter")
    ttk = pytest.importorskip("tkinter.ttk")
    root = _root()
    try:
        panel = RealizedPnlPanel(root, tk, ttk, record_dir=tmp_path, clock=lambda: date(2026, 3, 10))
        panel.start_var.set("2026-04-02")
        panel.end_var.set("2026-04-01")
        panel.reload_local()
        assert "종료일" in panel.status_var.get()
        assert panel.tree.get_children() == ()
    finally:
        root.destroy()
