"""Explicit USD cash-flow records, never inferred from account-value changes."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import io
import re

MAX_ROWS = 1000
FIELDS = {'reference', 'occurred_at', 'currency', 'amount_usd', 'kind'}


@dataclass(frozen=True, slots=True)
class CashFlow:
    reference: str
    occurred_at: str
    amount_usd: str
    kind: str


def parse_cashflows(text, now=None):
    """Read a user-reviewed broker export; positive deposits, negative withdrawals."""
    now = now or datetime.now(UTC)
    if not isinstance(text, str) or not text.strip() or len(text.encode('utf-8')) > 250_000:
        raise ValueError('cashflow_csv_invalid')
    reader = csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    if reader.fieldnames is None or set(reader.fieldnames) != FIELDS or len(reader.fieldnames) != len(FIELDS):
        raise ValueError('cashflow_csv_headers_invalid')
    rows, seen = [], set()
    for row in reader:
        if len(rows) >= MAX_ROWS or None in row or any(value is None for value in row.values()):
            raise ValueError('cashflow_csv_rows_invalid')
        reference = row['reference'].strip()
        if not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,100}', reference) or reference in seen:
            raise ValueError('cashflow_reference_invalid_or_duplicate')
        seen.add(reference)
        try:
            at = datetime.fromisoformat(row['occurred_at'].strip())
            amount = Decimal(row['amount_usd'].strip())
        except (ValueError, InvalidOperation) as exc:
            raise ValueError('cashflow_value_invalid') from exc
        if at.tzinfo is None or at.utcoffset() is None or at > now:
            raise ValueError('cashflow_timestamp_invalid')
        if row['currency'].strip() != 'USD' or not amount.is_finite() or amount == 0 or abs(amount) > 10_000_000 or amount.as_tuple().exponent < -4:
            raise ValueError('cashflow_currency_or_amount_invalid')
        kind = row['kind'].strip()
        if kind not in {'deposit', 'withdrawal'} or (kind == 'deposit') != (amount > 0):
            raise ValueError('cashflow_kind_or_sign_invalid')
        rows.append(CashFlow(reference, at.astimezone(UTC).isoformat(), str(amount), kind))
    if not rows:
        raise ValueError('cashflow_csv_empty')
    return tuple(rows), hashlib.sha256(text.encode('utf-8')).hexdigest()
