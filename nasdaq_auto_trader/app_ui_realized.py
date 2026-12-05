"""Realized P&L tab. Calculation lives in ``realized_pnl``; this file only draws it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .gui_theme import INK, PAPER, PAPER_RAISED
from .realized_pnl import (
    FxBasis,
    RealizedReport,
    RealizedRow,
    RealizedSummary,
    broker_inquiry_range,
    calculate_realized,
    preset_range,
)
from .realized_pnl_inquiry import read_execution_history
from .realized_pnl_sources import (
    default_record_dir,
    fills_from_history,
    load_local_records,
    merge_fills,
)


PROFIT_COLOR = "#C62828"
LOSS_COLOR = "#1565C0"
PRESET_NAMES = ("오늘", "1주", "1개월", "3개월", "올해", "전체")
_COLUMNS = (
    ("date", "일자", 118),
    ("symbol", "종목", 72),
    ("qty", "수량", 64),
    ("avg_buy", "평균매수가", 96),
    ("sell", "매도가", 84),
    ("pnl_usd", "손익(USD)", 96),
    ("pnl_pct_usd", "수익률(USD)", 96),
    ("pnl_krw", "손익(KRW)", 120),
    ("pnl_pct_krw", "수익률(KRW)", 96),
)
_SORT_FIELDS = {
    "date": "trade_date",
    "symbol": "symbol",
    "qty": "quantity",
    "avg_buy": "avg_buy_price",
    "sell": "sell_price",
    "pnl_usd": "pnl_usd",
    "pnl_pct_usd": "pnl_pct_usd",
    "pnl_krw": "pnl_krw",
    "pnl_pct_krw": "pnl_pct_krw",
}
METHOD_TEXT = (
    "원화 손익은 평균단가로 매수단가를 맞춘 뒤, 각 체결일의 원/달러 환율로 "
    "매수금액과 매도금액을 따로 환산합니다. 두 환율이 다르면 환차손익이 포함됩니다. "
    "거래일 환율이 없으면 아래 현재 환율로 대체하고, 그 사실을 표시합니다."
)
_FX_NOTES = {
    FxBasis.TRADE_DATE: "이번 조회는 체결일 환율만 사용했습니다. 환차손익이 포함됩니다.",
    FxBasis.CURRENT_RATE: (
        "거래일 환율이 없어 현재 환율로 환산했습니다. "
        "매수와 매도에 같은 환율을 쓰면 환차손익은 포함되지 않습니다."
    ),
    FxBasis.MIXED: (
        "일부 체결만 거래일 환율이 있어 나머지는 현재 환율로 대체했습니다. "
        "환차손익은 거래일 환율이 있는 금액에만 반영됩니다."
    ),
    FxBasis.MISSING: "환율이 없어 원화 손익을 계산하지 못했습니다.",
    FxBasis.NONE: "",
}


@dataclass(frozen=True, slots=True)
class RealizedRequest:
    start: date
    end: date
    current_usdkrw: float | None
    record_dir: Path


@dataclass(frozen=True, slots=True)
class RealizedPayload:
    report: RealizedReport
    source_note: str
    warnings: tuple[str, ...]


class RealizedPnlPanel:
    """Date range, summary, and sortable realized-P&L table."""

    def __init__(
        self,
        parent,
        tk_module,
        ttk_module,
        *,
        on_query: Callable[[], None] | None = None,
        record_dir: Path | None = None,
        clock: Callable[[], date] | None = None,
    ) -> None:
        self.parent = parent
        self.tk = tk_module
        self.ttk = ttk_module
        self.record_dir = Path(record_dir) if record_dir is not None else default_record_dir()
        self._clock = clock or date.today
        self.on_query = on_query or self.reload_local
        self.history_reader_factory: Callable[[], object | None] | None = None
        self._report: RealizedReport | None = None
        self._rows: tuple[RealizedRow, ...] = ()
        self._sort_column = "date"
        self._sort_descending = True
        today = self._clock()
        start, end = preset_range("1개월", today)
        self.start_var = tk_module.StringVar(value=start.isoformat())
        self.end_var = tk_module.StringVar(value=end.isoformat())
        self.rate_var = tk_module.StringVar(value="")
        self.view_var = tk_module.StringVar(value="symbol")
        self.headline_var = tk_module.StringVar(value="조회를 누르면 선택한 기간의 실현손익을 계산합니다.")
        self.detail_var = tk_module.StringVar(value="")
        self.note_var = tk_module.StringVar(value="")
        self.status_var = tk_module.StringVar(value="")
        self.preset_buttons: dict[str, object] = {}
        self._build()

    def _build(self) -> None:
        parent = self.parent
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        frame = self.ttk.Frame(parent, padding=(4, 8, 4, 4))
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(4, weight=1)
        self.frame = frame

        controls = self.ttk.Frame(frame)
        controls.grid(row=0, column=0, sticky="ew")
        self.ttk.Label(controls, text="시작").grid(row=0, column=0, padx=(0, 4))
        self.start_entry = self.ttk.Entry(controls, textvariable=self.start_var, width=12)
        self.start_entry.grid(row=0, column=1, padx=(0, 8))
        self.ttk.Label(controls, text="종료").grid(row=0, column=2, padx=(0, 4))
        self.end_entry = self.ttk.Entry(controls, textvariable=self.end_var, width=12)
        self.end_entry.grid(row=0, column=3, padx=(0, 8))
        for index, name in enumerate(PRESET_NAMES):
            button = self.ttk.Button(controls, text=name, command=lambda preset=name: self._use_preset(preset))
            button.grid(row=0, column=4 + index, padx=(0, 4))
            self.preset_buttons[name] = button
        self.query_button = self.ttk.Button(controls, text="조회", command=self.on_query)
        self.query_button.grid(row=0, column=10, padx=(8, 0))

        options = self.ttk.Frame(frame)
        options.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.ttk.Label(options, text="현재 환율").grid(row=0, column=0, padx=(0, 4))
        self.rate_entry = self.ttk.Entry(options, textvariable=self.rate_var, width=10)
        self.rate_entry.grid(row=0, column=1, padx=(0, 8))
        self.ttk.Label(options, text="원/달러 · 거래일 환율이 없을 때만 사용").grid(row=0, column=2, padx=(0, 16))
        self.ttk.Radiobutton(
            options, text="종목별", value="symbol", variable=self.view_var, command=self._render_current,
        ).grid(row=0, column=3, padx=(0, 8))
        self.ttk.Radiobutton(
            options, text="건별", value="trade", variable=self.view_var, command=self._render_current,
        ).grid(row=0, column=4)

        summary = self.ttk.LabelFrame(frame, text="요약", padding=(8, 6))
        summary.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        summary.columnconfigure(0, weight=1)
        self.headline_label = self.tk.Label(
            summary,
            textvariable=self.headline_var,
            anchor="w",
            justify="left",
            bg=PAPER,
            fg=INK,
            font=("Aptos", 12, "bold"),
        )
        self.headline_label.grid(row=0, column=0, sticky="ew")
        self.ttk.Label(summary, textvariable=self.detail_var, justify="left").grid(row=1, column=0, sticky="w")
        self.ttk.Label(summary, textvariable=self.note_var, justify="left", wraplength=980).grid(
            row=2, column=0, sticky="ew", pady=(4, 0),
        )

        self.method_label = self.ttk.Label(frame, text=METHOD_TEXT, justify="left", wraplength=980)
        self.method_label.grid(row=3, column=0, sticky="ew", pady=(6, 0))

        table = self.ttk.Frame(frame)
        table.grid(row=4, column=0, sticky="nsew", pady=(8, 0))
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self._configure_tree_style()
        self.tree = self.ttk.Treeview(
            table,
            columns=[key for key, _label, _width in _COLUMNS],
            show="headings",
            height=12,
            style="Realized.Treeview",
        )
        for key, label, width in _COLUMNS:
            self.tree.heading(key, text=label, command=lambda column=key: self.sort_by(column))
            self.tree.column(key, width=width, minwidth=56, anchor="w" if key == "symbol" else "e", stretch=True)
        self.tree.tag_configure("profit", foreground=PROFIT_COLOR)
        self.tree.tag_configure("loss", foreground=LOSS_COLOR)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll = self.ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        x_scroll = self.ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        self._refresh_headings()
        self.status_label = self.ttk.Label(
            frame,
            textvariable=self.status_var,
            justify="left",
            wraplength=980,
        )
        self.status_label.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        self.status_var.set(f"로컬 기록 폴더: {self.record_dir}")

    def _configure_tree_style(self) -> None:
        style = self.ttk.Style()
        style.configure(
            "Realized.Treeview",
            background=PAPER_RAISED,
            fieldbackground=PAPER_RAISED,
            font=("Aptos", 10),
        )
        style.configure("Realized.Treeview.Heading", font=("Aptos", 9, "bold"))
        style.map(
            "Realized.Treeview",
            foreground=_tree_style_map(style, "foreground"),
            background=_tree_style_map(style, "background"),
        )

    def _use_preset(self, name: str) -> None:
        start, end = preset_range(name, self._clock())
        self.start_var.set(start.isoformat())
        self.end_var.set(end.isoformat())
        self.on_query()

    def set_status(self, message: str) -> None:
        self.status_var.set(message)

    def snapshot_request(self) -> RealizedRequest | None:
        try:
            start = date.fromisoformat(str(self.start_var.get()).strip())
            end = date.fromisoformat(str(self.end_var.get()).strip())
        except ValueError:
            self.set_status("기간은 YYYY-MM-DD 형식이어야 합니다.")
            return None
        if end < start:
            self.set_status("종료일이 시작일보다 빠릅니다.")
            return None
        raw = str(self.rate_var.get()).strip().replace(",", "")
        current: float | None = None
        if raw:
            try:
                current = float(raw)
            except ValueError:
                self.set_status("현재 환율은 숫자로 입력하세요. 예: 1350")
                return None
            if current != current or current in {float("inf"), float("-inf")} or not 100 <= current <= 10000:
                self.set_status("현재 환율은 원/달러 기준 100 이상 10000 이하만 받습니다.")
                return None
        return RealizedRequest(start, end, current, self.record_dir)

    def reload_local(self) -> None:
        request = self.snapshot_request()
        if request is None:
            return
        self.show(self.collect(request, use_broker=False))

    def collect(self, request: RealizedRequest, *, use_broker: bool = True) -> RealizedPayload:
        local_fills, fx_history, warnings = load_local_records(request.record_dir)
        collected = list(warnings)
        broker_fills: tuple = ()
        ranges: tuple[tuple[str, str], ...] = ()
        if use_broker and self.history_reader_factory is not None:
            reader = None
            try:
                reader = self.history_reader_factory()
            except Exception:
                collected.append("증권사 체결조회를 시작하지 못했습니다. 로컬 기록만 표시합니다.")
            if reader is not None:
                inquiry_start, inquiry_end = broker_inquiry_range(request.start, request.end)
                history = read_execution_history(reader, inquiry_start, inquiry_end)
                broker_fills = fills_from_history(history.rows)
                collected.extend(history.warnings)
                ranges = history.ranges
        report = calculate_realized(
            merge_fills(local_fills, broker_fills),
            start=request.start,
            end=request.end,
            fx_history=fx_history,
            current_usdkrw=request.current_usdkrw,
        )
        return RealizedPayload(
            report,
            _source_note(len(local_fills), len(broker_fills), ranges),
            tuple(collected),
        )

    def show(self, payload: RealizedPayload) -> None:
        self._report = payload.report
        notes = [payload.source_note, _FX_NOTES.get(payload.report.summary.fx_basis, "")]
        if payload.report.summary.unmatched_sells:
            notes.append(
                f"보유 수량보다 큰 매도 {payload.report.summary.unmatched_sells}건은 빼고, 기존 보유는 유지했습니다."
            )
        notes.extend(payload.warnings)
        self.note_var.set(" ".join(note for note in notes if note))
        self._render_current()
        folder = f"로컬 기록 폴더: {self.record_dir}"
        if payload.report.summary.trade_count == 0:
            self.set_status(f"선택한 기간에 실현된 매도가 없습니다. {folder}")
        else:
            self.set_status(folder)

    def sort_by(self, column: str) -> None:
        if column == self._sort_column:
            self._sort_descending = not self._sort_descending
        else:
            self._sort_column = column
            self._sort_descending = column in {"date", "pnl_usd", "pnl_krw", "pnl_pct_usd", "pnl_pct_krw"}
        self._refresh_headings()
        self._render_current()

    def _render_current(self) -> None:
        report = self._report
        if report is None:
            return
        summary = report.summary
        if summary.trade_count == 0:
            self.headline_var.set("선택한 기간에 실현된 매도가 없습니다.")
            self.detail_var.set("")
            self.headline_label.configure(fg=INK)
            rows: tuple[RealizedRow, ...] = ()
        else:
            self.headline_var.set(format_headline(summary))
            self.detail_var.set(format_details(summary))
            self.headline_label.configure(fg=_pnl_color(summary.pnl_usd))
            view = str(self.view_var.get())
            rows = report.by_trade if view == "trade" else report.by_symbol
        self._rows = tuple(_sorted_rows(rows, self._sort_column, self._sort_descending))
        self._fill_tree(self._rows)

    def _fill_tree(self, rows: tuple[RealizedRow, ...]) -> None:
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        for row in rows:
            pnl = row.pnl_usd
            tag = "profit" if pnl > 0 else "loss" if pnl < 0 else ""
            self.tree.insert("", "end", values=_row_values(row), tags=(tag,) if tag else ())

    def _refresh_headings(self) -> None:
        for key, label, _width in _COLUMNS:
            mark = ""
            if key == self._sort_column:
                mark = " ▼" if self._sort_descending else " ▲"
            self.tree.heading(key, text=label + mark, command=lambda column=key: self.sort_by(column))


def format_headline(summary: RealizedSummary) -> str:
    return (
        f"실현손익  USD {format_signed_usd(summary.pnl_usd)} ({format_pct(summary.pnl_pct_usd)})"
        f"    KRW {format_signed_krw(summary.pnl_krw)} ({format_pct(summary.pnl_pct_krw)})"
    )


def format_details(summary: RealizedSummary) -> str:
    return "\n".join(
        (
            f"매수금액  USD {format_usd(summary.buy_amount_usd)}    KRW {format_krw(summary.buy_amount_krw)}",
            f"매도금액  USD {format_usd(summary.sell_amount_usd)}    KRW {format_krw(summary.sell_amount_krw)}",
            f"{_cost_text('수수료', summary.fee_usd, summary.fee_krw, summary.fee_basis)}"
            f"    {_cost_text('세금', summary.tax_usd, summary.tax_krw, summary.tax_basis)}",
        )
    )


def format_signed_usd(value: float) -> str:
    return f"{'+' if value > 0 else ''}{value:,.2f}"


def format_usd(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:,.2f}"


def format_signed_krw(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{'+' if value > 0 else ''}{value:,.0f}원"


def format_krw(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:,.0f}원"


def format_pct(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{'+' if value > 0 else ''}{value:,.2f}%"


def format_qty(value: float) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".") or "0"


def format_price(value: float) -> str:
    return f"{value:,.4f}"


def _cost_text(label: str, usd: float | None, krw: float | None, basis: str) -> str:
    if basis == "absent" or usd is None:
        return f"{label} 없음"
    suffix = " (일부 체결만)" if basis == "partial" else ""
    return f"{label} USD {format_usd(usd)} / KRW {format_krw(krw)}{suffix}"


def _pnl_color(value: float) -> str:
    if value > 0:
        return PROFIT_COLOR
    if value < 0:
        return LOSS_COLOR
    return INK


def _row_values(row: RealizedRow) -> tuple[str, ...]:
    return (
        row.date_label,
        row.symbol,
        format_qty(row.quantity),
        format_price(row.avg_buy_price),
        format_price(row.sell_price),
        format_signed_usd(row.pnl_usd),
        format_pct(row.pnl_pct_usd),
        format_signed_krw(row.pnl_krw),
        format_pct(row.pnl_pct_krw),
    )


def _sorted_rows(rows: tuple[RealizedRow, ...], column: str, descending: bool) -> list[RealizedRow]:
    field = _SORT_FIELDS[column]

    def present(row: RealizedRow) -> bool:
        return getattr(row, field) is not None

    known = [row for row in rows if present(row)]
    missing = [row for row in rows if not present(row)]
    known.sort(key=lambda row: getattr(row, field), reverse=descending)
    return known + missing


def _tree_style_map(style, option: str):
    mapped = style.map("Treeview", query_opt=option)
    if not isinstance(mapped, (list, tuple)):
        return []
    return [item for item in mapped if item[:2] != ("!disabled", "!selected")]


def _source_note(local_count: int, broker_count: int, ranges: tuple[tuple[str, str], ...]) -> str:
    if ranges:
        broker = f"증권사 체결내역 {broker_count}건 ({ranges[0][0]}~{ranges[-1][1]}, 읽기 전용 조회)"
    else:
        broker = "증권사 체결내역 없음"
    return (
        f"자료: 로컬 {local_count}건 · {broker} · 평균단가. "
        "증권사 조회는 종료일 기준 최근 1년이고, 표에는 선택 기간에 실현된 매도만 나옵니다."
    )
