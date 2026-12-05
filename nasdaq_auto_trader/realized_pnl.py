"""Average-cost realized P&L in USD and KRW.

The desktop holdings path prices a position at its average fill price and keeps
fees outside that average (see ``backtest_execution``). This module uses the
same rule for closed sells. It does not place orders or read credentials.

KRW amounts convert each fill at that fill's own USD/KRW rate. A sell then
subtracts the allocated KRW cost of the shares, so a move in the exchange rate
between the buy and the sell is part of the KRW result. When a fill has no
trade-date rate, an explicit current rate can stand in for that fill only.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from math import isfinite


class FxBasis(StrEnum):
    TRADE_DATE = "trade_date"
    CURRENT_RATE = "current_rate"
    MIXED = "mixed"
    MISSING = "missing"
    NONE = "none"


_PROFIT_EPS = 1e-9
_QTY_EPS = 1e-8


@dataclass(frozen=True, slots=True)
class FxQuote:
    """One USD/KRW observation. ``day`` is the calendar date it applies to."""

    day: date
    usdkrw: float


@dataclass(frozen=True, slots=True)
class Fill:
    """One executed buy or sell. ``side`` is ``buy`` or ``sell``."""

    trade_date: date
    symbol: str
    side: str
    quantity: float
    price: float
    fee_usd: float = 0.0
    tax_usd: float = 0.0
    usdkrw: float | None = None
    fee_known: bool = False
    tax_known: bool = False
    order_id: str = ""
    moment: datetime | None = None
    sequence: int = 0


@dataclass(frozen=True, slots=True)
class RealizedRow:
    trade_date: date
    date_label: str
    symbol: str
    quantity: float
    avg_buy_price: float
    sell_price: float
    pnl_usd: float
    pnl_pct_usd: float | None
    pnl_krw: float | None
    pnl_pct_krw: float | None
    buy_amount_usd: float
    sell_amount_usd: float
    buy_amount_krw: float | None
    sell_amount_krw: float | None
    fee_usd: float | None
    tax_usd: float | None
    fee_krw: float | None
    tax_krw: float | None
    fee_basis: str
    tax_basis: str
    fx_basis: FxBasis
    trade_count: int = 1


@dataclass(frozen=True, slots=True)
class RealizedSummary:
    pnl_usd: float
    pnl_krw: float | None
    pnl_pct_usd: float | None
    pnl_pct_krw: float | None
    buy_amount_usd: float
    sell_amount_usd: float
    buy_amount_krw: float | None
    sell_amount_krw: float | None
    fee_usd: float | None
    tax_usd: float | None
    fee_krw: float | None
    tax_krw: float | None
    fee_basis: str
    tax_basis: str
    fx_basis: FxBasis
    unmatched_sells: int
    trade_count: int


@dataclass(frozen=True, slots=True)
class RealizedReport:
    start: date
    end: date
    cost_method: str
    summary: RealizedSummary
    by_symbol: tuple[RealizedRow, ...]
    by_trade: tuple[RealizedRow, ...]


@dataclass
class _Pool:
    qty: float = 0.0
    cost_usd: float = 0.0
    fee_usd: float = 0.0
    tax_usd: float = 0.0
    cost_krw: float = 0.0
    fee_krw: float = 0.0
    tax_krw: float = 0.0
    krw_ok: bool = True
    fee_known: bool = True
    tax_known: bool = True
    sources: set[str] | None = None

    def __post_init__(self) -> None:
        if self.sources is None:
            self.sources = set()


def shift_months(day: date, months: int) -> date:
    """Move a calendar date by whole months, clamping the day to the month."""

    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def preset_range(name: str, today: date) -> tuple[date, date]:
    """Inclusive display window for a Korean preset label."""

    if name == "오늘":
        return today, today
    if name == "1주":
        return today - timedelta(days=7), today
    if name == "1개월":
        return shift_months(today, -1), today
    if name == "3개월":
        return shift_months(today, -3), today
    if name == "올해":
        return date(today.year, 1, 1), today
    if name == "전체":
        return date(2000, 1, 1), today
    raise ValueError(f"unknown preset: {name}")


def broker_inquiry_range(start: date, end: date) -> tuple[date, date]:
    """Trailing year of executions ending on ``end``.

    Average cost needs buys from before the display window. The read-only
    history call stays inside the year that ends on the selected end date so a
    wide preset cannot fan out into an unbounded number of requests.
    """

    if end < start:
        raise ValueError("end before start")
    inquiry_start = end - timedelta(days=366)
    return inquiry_start, end


def calculate_realized(
    fills: tuple[Fill, ...] | list[Fill],
    *,
    start: date,
    end: date,
    fx_history: tuple[FxQuote, ...] | list[FxQuote] = (),
    current_usdkrw: float | None = None,
) -> RealizedReport:
    """Realize sells whose trade date is inside ``[start, end]``.

    Earlier sells still consume inventory so later sales use the remaining
    average cost. Sells larger than the open quantity are counted as unmatched
    and leave the open quantity unchanged.
    """

    if end < start:
        raise ValueError("end before start")
    current = valid_usdkrw(current_usdkrw)
    history = tuple(sorted(fx_history, key=lambda quote: quote.day))
    pools: dict[str, _Pool] = {}
    closed: list[RealizedRow] = []
    unmatched = 0
    ordered = sorted(fills, key=_fill_sort_key)
    for fill in ordered:
        if fill.side == "buy":
            _apply_buy(pools, fill, history, current)
            continue
        if fill.side != "sell":
            continue
        row = _apply_sell(pools, fill, history, current)
        if row is None:
            unmatched += 1
            continue
        if start <= fill.trade_date <= end:
            closed.append(row)
    by_symbol = _group_symbols(closed)
    summary = _summarize(closed, unmatched)
    return RealizedReport(
        start=start,
        end=end,
        cost_method="average_cost",
        summary=summary,
        by_symbol=by_symbol,
        by_trade=tuple(closed),
    )


def _fill_sort_key(fill: Fill) -> tuple[datetime, int, str]:
    moment = fill.moment
    if moment is None:
        moment = datetime(
            fill.trade_date.year,
            fill.trade_date.month,
            fill.trade_date.day,
            tzinfo=timezone.utc,
        )
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    return moment, fill.sequence, fill.order_id


def valid_usdkrw(value: float | None) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    rate = float(value)
    if not isfinite(rate) or rate < 100 or rate > 10000:
        return None
    return rate


def _rate_for(
    fill: Fill,
    history: tuple[FxQuote, ...],
    current: float | None,
) -> tuple[float | None, str]:
    own = valid_usdkrw(fill.usdkrw)
    if own is not None:
        return own, FxBasis.TRADE_DATE.value
    applicable = [quote.usdkrw for quote in history if quote.day <= fill.trade_date]
    if applicable:
        rate = valid_usdkrw(applicable[-1])
        if rate is not None:
            return rate, FxBasis.TRADE_DATE.value
    if current is not None:
        return current, FxBasis.CURRENT_RATE.value
    return None, FxBasis.MISSING.value


def _apply_buy(
    pools: dict[str, _Pool],
    fill: Fill,
    history: tuple[FxQuote, ...],
    current: float | None,
) -> None:
    pool = pools.setdefault(fill.symbol, _Pool())
    rate, source = _rate_for(fill, history, current)
    pool.qty += fill.quantity
    pool.cost_usd += fill.quantity * fill.price
    if fill.fee_known:
        pool.fee_usd += fill.fee_usd
    else:
        pool.fee_known = False
    if fill.tax_known:
        pool.tax_usd += fill.tax_usd
    else:
        pool.tax_known = False
    if rate is None:
        pool.krw_ok = False
        return
    pool.sources.add(source)
    pool.cost_krw += fill.quantity * fill.price * rate
    if fill.fee_known:
        pool.fee_krw += fill.fee_usd * rate
    if fill.tax_known:
        pool.tax_krw += fill.tax_usd * rate


def _apply_sell(
    pools: dict[str, _Pool],
    fill: Fill,
    history: tuple[FxQuote, ...],
    current: float | None,
) -> RealizedRow | None:
    pool = pools.get(fill.symbol)
    if pool is None or fill.quantity > pool.qty + _QTY_EPS or pool.qty <= _QTY_EPS:
        return None
    quantity = min(fill.quantity, pool.qty)
    ratio = quantity / pool.qty
    buy_amount = pool.cost_usd * ratio
    sell_amount = quantity * fill.price
    fee_usd, fee_basis = _known_cost(pool.fee_known, pool.fee_usd * ratio, fill.fee_known, fill.fee_usd)
    tax_usd, tax_basis = _known_cost(pool.tax_known, pool.tax_usd * ratio, fill.tax_known, fill.tax_usd)
    pnl_usd = sell_amount - buy_amount
    if fee_usd is not None:
        pnl_usd -= fee_usd
    if tax_usd is not None:
        pnl_usd -= tax_usd
    sell_rate, sell_source = _rate_for(fill, history, current)
    krw_ok = pool.krw_ok and sell_rate is not None
    buy_krw = sell_krw = fee_krw = tax_krw = pnl_krw = None
    basis = FxBasis.MISSING
    if krw_ok:
        assert sell_rate is not None
        buy_krw = pool.cost_krw * ratio
        sell_krw = sell_amount * sell_rate
        fee_krw, _fee_basis_krw = _known_cost(
            pool.fee_known, pool.fee_krw * ratio, fill.fee_known, fill.fee_usd * sell_rate,
        )
        tax_krw, _tax_basis_krw = _known_cost(
            pool.tax_known, pool.tax_krw * ratio, fill.tax_known, fill.tax_usd * sell_rate,
        )
        pnl_krw = sell_krw - buy_krw
        if fee_krw is not None:
            pnl_krw -= fee_krw
        if tax_krw is not None:
            pnl_krw -= tax_krw
        basis = _combine_basis(set(pool.sources or ()), sell_source)
    _consume(pool, ratio, pool.fee_known, pool.tax_known)
    if pool.qty <= _QTY_EPS:
        pools.pop(fill.symbol, None)
    return RealizedRow(
        trade_date=fill.trade_date,
        date_label=fill.trade_date.isoformat(),
        symbol=fill.symbol,
        quantity=quantity,
        avg_buy_price=buy_amount / quantity,
        sell_price=fill.price,
        pnl_usd=pnl_usd,
        pnl_pct_usd=_pct(pnl_usd, buy_amount),
        pnl_krw=pnl_krw,
        pnl_pct_krw=_pct(pnl_krw, buy_krw),
        buy_amount_usd=buy_amount,
        sell_amount_usd=sell_amount,
        buy_amount_krw=buy_krw,
        sell_amount_krw=sell_krw,
        fee_usd=fee_usd,
        tax_usd=tax_usd,
        fee_krw=fee_krw,
        tax_krw=tax_krw,
        fee_basis=fee_basis,
        tax_basis=tax_basis,
        fx_basis=basis,
    )


def _consume(pool: _Pool, ratio: float, fee_known: bool, tax_known: bool) -> None:
    pool.qty *= 1 - ratio
    pool.cost_usd *= 1 - ratio
    pool.cost_krw *= 1 - ratio
    if fee_known:
        pool.fee_usd *= 1 - ratio
        pool.fee_krw *= 1 - ratio
    if tax_known:
        pool.tax_usd *= 1 - ratio
        pool.tax_krw *= 1 - ratio


def _combine_basis(sources: set[str], sell_source: str) -> FxBasis:
    sources.add(sell_source)
    sources.discard(FxBasis.MISSING.value)
    if not sources:
        return FxBasis.MISSING
    if sources == {FxBasis.TRADE_DATE.value}:
        return FxBasis.TRADE_DATE
    if sources == {FxBasis.CURRENT_RATE.value}:
        return FxBasis.CURRENT_RATE
    return FxBasis.MIXED


def _pct(pnl: float | None, basis: float | None) -> float | None:
    if pnl is None or basis is None or abs(basis) <= _PROFIT_EPS:
        return None
    return pnl / basis * 100


def _group_symbols(rows: list[RealizedRow]) -> tuple[RealizedRow, ...]:
    grouped: dict[str, list[RealizedRow]] = {}
    for row in rows:
        grouped.setdefault(row.symbol, []).append(row)
    combined = tuple(
        _combine_rows(symbol, items)
        for symbol, items in sorted(grouped.items())
    )
    return combined


def _combine_rows(symbol: str, rows: list[RealizedRow]) -> RealizedRow:
    quantity = sum(row.quantity for row in rows)
    buy_amount = sum(row.buy_amount_usd for row in rows)
    sell_amount = sum(row.sell_amount_usd for row in rows)
    pnl_usd = sum(row.pnl_usd for row in rows)
    dates = [row.trade_date for row in rows]
    first, last = min(dates), max(dates)
    label = first.isoformat() if first == last else f"{first.isoformat()}~{last.isoformat()}"
    krw_rows = [row for row in rows if row.pnl_krw is not None and row.buy_amount_krw is not None]
    if len(krw_rows) == len(rows):
        buy_krw = sum(row.buy_amount_krw or 0.0 for row in rows)
        sell_krw = sum(row.sell_amount_krw or 0.0 for row in rows)
        pnl_krw = sum(row.pnl_krw or 0.0 for row in rows)
    else:
        buy_krw = sell_krw = pnl_krw = None
    fee_usd = _sum_known(row.fee_usd for row in rows)
    tax_usd = _sum_known(row.tax_usd for row in rows)
    fee_krw = _sum_known(row.fee_krw for row in rows)
    tax_krw = _sum_known(row.tax_krw for row in rows)
    return RealizedRow(
        trade_date=last,
        date_label=label,
        symbol=symbol,
        quantity=quantity,
        avg_buy_price=buy_amount / quantity,
        sell_price=sell_amount / quantity,
        pnl_usd=pnl_usd,
        pnl_pct_usd=_pct(pnl_usd, buy_amount),
        pnl_krw=pnl_krw,
        pnl_pct_krw=_pct(pnl_krw, buy_krw),
        buy_amount_usd=buy_amount,
        sell_amount_usd=sell_amount,
        buy_amount_krw=buy_krw,
        sell_amount_krw=sell_krw,
        fee_usd=fee_usd,
        tax_usd=tax_usd,
        fee_krw=fee_krw,
        tax_krw=tax_krw,
        fee_basis=_merge_cost_basis(row.fee_basis for row in rows),
        tax_basis=_merge_cost_basis(row.tax_basis for row in rows),
        fx_basis=_merge_basis(row.fx_basis for row in rows),
        trade_count=len(rows),
    )


def _sum_known(values) -> float | None:
    known = [value for value in values if value is not None]
    if not known:
        return None
    return float(sum(known))


def _known_cost(
    pool_known: bool,
    pool_amount: float,
    fill_known: bool,
    fill_amount: float,
) -> tuple[float | None, str]:
    parts: list[float] = []
    if pool_known:
        parts.append(pool_amount)
    if fill_known:
        parts.append(fill_amount)
    if not parts:
        return None, "absent"
    if pool_known and fill_known:
        return float(sum(parts)), "recorded"
    return float(sum(parts)), "partial"


def _merge_cost_basis(labels) -> str:
    values = list(labels)
    if not values or all(label == "absent" for label in values):
        return "absent"
    if all(label == "recorded" for label in values):
        return "recorded"
    return "partial"


def _merge_basis(values) -> FxBasis:
    bases = set(values)
    if not bases or bases == {FxBasis.NONE}:
        return FxBasis.NONE
    if FxBasis.MISSING in bases and len(bases) > 1:
        return FxBasis.MISSING
    if len(bases) == 1:
        return bases.pop()
    if bases <= {FxBasis.TRADE_DATE, FxBasis.CURRENT_RATE, FxBasis.MIXED}:
        return FxBasis.MIXED
    return FxBasis.MISSING


def _summarize(trades: list[RealizedRow], unmatched: int) -> RealizedSummary:
    if not trades:
        return RealizedSummary(
            pnl_usd=0.0,
            pnl_krw=None,
            pnl_pct_usd=None,
            pnl_pct_krw=None,
            buy_amount_usd=0.0,
            sell_amount_usd=0.0,
            buy_amount_krw=None,
            sell_amount_krw=None,
            fee_usd=None,
            tax_usd=None,
            fee_krw=None,
            tax_krw=None,
            fee_basis="absent",
            tax_basis="absent",
            fx_basis=FxBasis.NONE,
            unmatched_sells=unmatched,
            trade_count=0,
        )
    buy_amount = sum(row.buy_amount_usd for row in trades)
    sell_amount = sum(row.sell_amount_usd for row in trades)
    pnl_usd = sum(row.pnl_usd for row in trades)
    krw_complete = all(row.pnl_krw is not None and row.buy_amount_krw is not None for row in trades)
    if krw_complete:
        buy_krw = sum(row.buy_amount_krw or 0.0 for row in trades)
        sell_krw = sum(row.sell_amount_krw or 0.0 for row in trades)
        pnl_krw = sum(row.pnl_krw or 0.0 for row in trades)
    else:
        buy_krw = sell_krw = pnl_krw = None
    fee_usd = _sum_known(row.fee_usd for row in trades)
    tax_usd = _sum_known(row.tax_usd for row in trades)
    fee_krw = _sum_known(row.fee_krw for row in trades)
    tax_krw = _sum_known(row.tax_krw for row in trades)
    fee_basis = _merge_cost_basis(row.fee_basis for row in trades)
    tax_basis = _merge_cost_basis(row.tax_basis for row in trades)
    if not krw_complete:
        fee_krw = None
        tax_krw = None
    return RealizedSummary(
        pnl_usd=pnl_usd,
        pnl_krw=pnl_krw,
        pnl_pct_usd=_pct(pnl_usd, buy_amount),
        pnl_pct_krw=_pct(pnl_krw, buy_krw),
        buy_amount_usd=buy_amount,
        sell_amount_usd=sell_amount,
        buy_amount_krw=buy_krw,
        sell_amount_krw=sell_krw,
        fee_usd=fee_usd,
        tax_usd=tax_usd,
        fee_krw=fee_krw,
        tax_krw=tax_krw,
        fee_basis=fee_basis,
        tax_basis=tax_basis,
        fx_basis=_merge_basis(row.fx_basis for row in trades),
        unmatched_sells=unmatched,
        trade_count=len(trades),
    )

