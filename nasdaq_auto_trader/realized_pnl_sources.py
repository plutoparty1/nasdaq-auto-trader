"""Read local fill files and broker history rows. Never submits an order."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .brokers.kis_history import history_submitted_at, is_original_order
from .quant_data.resources import application_data_root
from .realized_pnl import Fill, FxQuote, valid_usdkrw

_EASTERN = ZoneInfo("America/New_York")


_FILL_FILES = ("fills.jsonl", "trades.jsonl")
_CCNL_JSONL = "inquire-ccnl.jsonl"
_CCNL_JSON = "inquire-ccnl.json"
_FX_FILE = "usdkrw.csv"
_DATE_KEYS = ("trade_date", "date", "ord_dt", "ccld_dt", "timestamp")
_SYMBOL_KEYS = ("symbol", "pdno", "ticker")
_SIDE_KEYS = ("side", "sll_buy_dvsn_cd", "action")
_QTY_KEYS = ("quantity", "qty", "filled_quantity", "ft_ccld_qty", "ccld_qty")
_PRICE_KEYS = ("price", "average_fill_price", "ft_ccld_unpr3", "ft_ccld_unpr")
_FEE_KEYS = ("fee_usd", "fee")
_TAX_KEYS = ("tax_usd", "tax")
_FX_KEYS = ("usdkrw", "bass_exrt", "exrt", "frst_bltn_exrt")


def default_record_dir() -> Path:
    return application_data_root() / "realized_pnl"


def load_local_records(directory: Path) -> tuple[tuple[Fill, ...], tuple[FxQuote, ...], tuple[str, ...]]:
    """Load fills and FX observations from ``directory``. Missing files are empty."""

    warnings: list[str] = []
    fills: list[Fill] = []
    if not directory.exists():
        return (), (), ()
    for name in _FILL_FILES:
        path = directory / name
        if path.is_file():
            parsed, skipped = _read_jsonl(path, _fill_from_mapping)
            fills.extend(parsed)
            if skipped:
                warnings.append(f"{name}에서 {skipped}줄을 건너뛰었습니다.")
    ccnl_path = directory / _CCNL_JSONL
    if ccnl_path.is_file():
        parsed, skipped = _read_jsonl(ccnl_path, _fill_from_ccnl)
        fills.extend(parsed)
        if skipped:
            warnings.append(f"{_CCNL_JSONL}에서 {skipped}줄을 건너뛰었습니다.")
    ccnl_json = directory / _CCNL_JSON
    if ccnl_json.is_file():
        parsed, skipped = _read_json_array(ccnl_json)
        fills.extend(parsed)
        if skipped:
            warnings.append(f"{_CCNL_JSON}에서 {skipped}건을 건너뛰었습니다.")
    fx, fx_warning = load_fx_csv(directory / _FX_FILE)
    if fx_warning:
        warnings.append(fx_warning)
    return tuple(fills), fx, tuple(warnings)


def load_fx_csv(path: Path) -> tuple[tuple[FxQuote, ...], str]:
    if not path.is_file():
        return (), ""
    quotes: list[FxQuote] = []
    skipped = 0
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                quote = _fx_from_row(row)
                if quote is None:
                    skipped += 1
                else:
                    quotes.append(quote)
    except OSError:
        return (), f"{path.name}을 읽지 못했습니다."
    quotes.sort(key=lambda item: item.day)
    warning = f"{path.name}에서 {skipped}줄을 건너뛰었습니다." if skipped else ""
    return tuple(quotes), warning


def fills_from_history(rows: Iterable[object]) -> tuple[Fill, ...]:
    """Convert duck-typed order-history rows that already have a positive fill."""

    fills: list[Fill] = []
    seen: set[tuple[str, str, str]] = set()
    for sequence, item in enumerate(rows):
        fill = _fill_from_history(item, sequence)
        if fill is None:
            continue
        if fill.order_id:
            key = (fill.order_id, fill.symbol, fill.side)
            if key in seen:
                continue
            seen.add(key)
        fills.append(fill)
    return tuple(fills)


def merge_fills(local: Iterable[Fill], broker: Iterable[Fill]) -> tuple[Fill, ...]:
    """Prefer a local row when the same order id carries a fee or an FX rate."""

    chosen: dict[tuple[str, str, str], Fill] = {}
    anonymous: list[Fill] = []
    broker_fills = list(broker)
    soft = {
        (
            fill.trade_date,
            fill.symbol,
            fill.side,
            round(fill.quantity, 8),
            round(fill.price, 8),
        )
        for fill in broker_fills
    }
    for fill in broker_fills:
        if fill.order_id:
            chosen[(fill.order_id, fill.symbol, fill.side)] = fill
        else:
            anonymous.append(fill)
    for fill in local:
        if fill.order_id:
            key = (fill.order_id, fill.symbol, fill.side)
            current = chosen.get(key)
            chosen[key] = fill if current is None or _richer(fill, current) else current
            continue
        soft_key = (
            fill.trade_date,
            fill.symbol,
            fill.side,
            round(fill.quantity, 8),
            round(fill.price, 8),
        )
        if soft_key in soft:
            continue
        anonymous.append(fill)
    return tuple(sorted([*chosen.values(), *anonymous], key=_merge_key))


def _richer(left: Fill, right: Fill) -> bool:
    return (left.fee_known, left.tax_known, left.usdkrw is not None) > (
        right.fee_known,
        right.tax_known,
        right.usdkrw is not None,
    )


def _merge_key(fill: Fill) -> tuple[date, int, str]:
    return fill.trade_date, fill.sequence, fill.order_id


def _read_jsonl(path: Path, parser) -> tuple[list[Fill], int]:
    fills: list[Fill] = []
    skipped = 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], 1
    for sequence, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        fill = parser(payload, sequence) if isinstance(payload, Mapping) else None
        if fill is None:
            skipped += 1
        else:
            fills.append(fill)
    return fills, skipped


def _read_json_array(path: Path) -> tuple[list[Fill], int]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], 1
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, Mapping):
        rows = payload.get("output")
    else:
        rows = None
    if not isinstance(rows, list):
        return [], 1
    fills: list[Fill] = []
    skipped = 0
    for sequence, row in enumerate(rows):
        fill = _fill_from_ccnl(row, sequence) if isinstance(row, Mapping) else None
        if fill is None:
            skipped += 1
        else:
            fills.append(fill)
    return fills, skipped


def _fill_from_mapping(row: Mapping[str, object], sequence: int) -> Fill | None:
    if _looks_like_ccnl(row):
        return _fill_from_ccnl(row, sequence)
    symbol = _text(_first(row, _SYMBOL_KEYS)).upper()
    side = _side(_first(row, _SIDE_KEYS))
    quantity = _number(_first(row, _QTY_KEYS))
    price = _number(_first(row, _PRICE_KEYS))
    trade_date = _trade_date(_first(row, _DATE_KEYS))
    if not symbol or side is None or quantity is None or price is None or trade_date is None:
        return None
    if quantity <= 0 or price <= 0:
        return None
    fee, fee_known = _optional_number(row, _FEE_KEYS)
    tax, tax_known = _optional_number(row, _TAX_KEYS)
    if (fee_known and fee < 0) or (tax_known and tax < 0):
        return None
    return Fill(
        trade_date=trade_date,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        fee_usd=fee if fee_known else 0.0,
        tax_usd=tax if tax_known else 0.0,
        usdkrw=_fx_value(row),
        fee_known=fee_known,
        tax_known=tax_known,
        order_id=_text(_first(row, ("order_id", "odno"))),
        moment=_moment(_first(row, ("timestamp", "trade_date", "date"))),
        sequence=sequence,
    )


def _fill_from_ccnl(row: Mapping[str, object], sequence: int) -> Fill | None:
    if not _looks_like_ccnl(row) or not is_original_order(dict(row)):
        return None
    symbol = _text(row.get("pdno") or row.get("symbol")).upper()
    side = _side(row.get("sll_buy_dvsn_cd"))
    quantity = _number(_first(row, ("ft_ccld_qty", "ccld_qty")))
    price = _number(_first(row, ("ft_ccld_unpr3", "ft_ccld_unpr")))
    trade_date = _trade_date(row.get("ord_dt") or row.get("ccld_dt"))
    if not symbol or side is None or quantity is None or price is None or trade_date is None:
        return None
    if quantity <= 0 or price <= 0:
        return None
    moment = history_submitted_at(dict(row))
    return Fill(
        trade_date=trade_date,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        usdkrw=_fx_value(row),
        order_id=_text(row.get("odno")),
        moment=moment,
        sequence=sequence,
    )


def _fill_from_history(item: object, sequence: int) -> Fill | None:
    if getattr(item, "is_original_order", True) is False:
        return None
    side = _side(getattr(item, "side", None))
    quantity = _number(getattr(item, "filled_quantity", None))
    price = _number(getattr(item, "average_fill_price", None))
    moment = getattr(item, "submitted_at", None)
    if side is None or quantity is None or price is None or quantity <= 0 or price <= 0:
        return None
    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    trade_date = moment.astimezone(_EASTERN).date()
    symbol = _text(getattr(item, "symbol", "")).upper()
    if not symbol:
        return None
    return Fill(
        trade_date=trade_date,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        order_id=_text(getattr(item, "order_id", "")),
        moment=moment.astimezone(timezone.utc),
        sequence=sequence,
    )


def _looks_like_ccnl(row: Mapping[str, object]) -> bool:
    return "sll_buy_dvsn_cd" in row or "ft_ccld_qty" in row


def _fx_from_row(row: Mapping[str, str]) -> FxQuote | None:
    raw_day = row.get("date") or row.get("timestamp") or row.get("day") or ""
    trade_date = _trade_date(raw_day)
    rate = valid_usdkrw(_number(row.get("usdkrw")))
    if trade_date is None or rate is None:
        return None
    return FxQuote(trade_date, rate)


def _fx_value(row: Mapping[str, object]) -> float | None:
    for key in _FX_KEYS:
        if key in row:
            return valid_usdkrw(_number(row.get(key)))
    return None


def _optional_number(row: Mapping[str, object], keys: tuple[str, ...]) -> tuple[float, bool]:
    for key in keys:
        if key in row:
            number = _number(row.get(key))
            if number is None:
                return 0.0, False
            return number, True
    return 0.0, False


def _first(row: Mapping[str, object], keys: tuple[str, ...]) -> object:
    for key in keys:
        if key in row and row.get(key) not in (None, ""):
            return row.get(key)
    return None


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _side(value: object) -> str | None:
    text = _text(value).lower()
    if text in {"buy", "b", "02"}:
        return "buy"
    if text in {"sell", "s", "01"}:
        return "sell"
    return None


def _number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if number != number or number in {float("inf"), float("-inf")}:
        return None
    return number


def _trade_date(value: object) -> date | None:
    text = _text(value)
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    digits = text[:8]
    if len(digits) == 8 and digits.isdigit():
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    return None


def _moment(value: object) -> datetime | None:
    text = _text(value)
    if "T" not in text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
