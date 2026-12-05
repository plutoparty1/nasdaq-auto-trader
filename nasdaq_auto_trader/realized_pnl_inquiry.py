"""Read-only execution history for realized P&L.

The only broker method this module calls is ``list_order_history``. On the KIS
client that method is a GET of ``/uapi/overseas-stock/v1/trading/inquire-ccnl``.
Order, amend, and cancel endpoints are not referenced here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta


_HISTORY_METHOD = "list_order_history"
_CHUNK_DAYS = 31
_MAX_CHUNKS = 18


@dataclass(frozen=True, slots=True)
class HistoryRead:
    rows: tuple[object, ...]
    warnings: tuple[str, ...]
    ranges: tuple[tuple[str, str], ...]


def is_test_double(value: object) -> bool:
    return type(value).__name__ in {"Mock", "MagicMock", "AsyncMock", "NonCallableMock"}


def history_reader_from_factory(create: object) -> object | None:
    """Return a broker that exposes list_order_history, or None."""

    if not callable(create) or is_test_double(create):
        return None
    engine = create()
    broker = getattr(engine, "broker", None)
    method = getattr(broker, _HISTORY_METHOD, None)
    if broker is None or not callable(method) or is_test_double(method):
        return None
    return broker


def read_execution_history(reader: object, start: date, end: date) -> HistoryRead:
    """Page ``list_order_history`` across inclusive 31-day chunks."""

    method = getattr(reader, _HISTORY_METHOD, None)
    if not callable(method) or is_test_double(method):
        return HistoryRead((), ("체결내역 조회를 지원하지 않는 모드입니다.",), ())
    if end < start:
        return HistoryRead((), ("조회 종료일이 시작일보다 빠릅니다.",), ())
    rows: list[object] = []
    ranges: list[tuple[str, str]] = []
    warnings: list[str] = []
    for index, (chunk_start, chunk_end) in enumerate(_chunks(start, end)):
        if index >= _MAX_CHUNKS:
            warnings.append("체결내역 조회는 최근 구간만 읽었습니다.")
            break
        start_text = chunk_start.strftime("%Y%m%d")
        end_text = chunk_end.strftime("%Y%m%d")
        try:
            page = method(start_text, end_text)
        except Exception:
            warnings.append(
                "체결내역 조회가 중간에 멈췄습니다. 이미 읽은 범위만 반영했고, 평균단가가 다를 수 있습니다."
            )
            break
        ranges.append((start_text, end_text))
        if page:
            rows.extend(page)
    return HistoryRead(tuple(rows), tuple(warnings), tuple(ranges))


def _chunks(start: date, end: date) -> tuple[tuple[date, date], ...]:
    chunks: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=_CHUNK_DAYS - 1))
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return tuple(chunks)

