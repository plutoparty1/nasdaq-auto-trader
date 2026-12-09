"""Reconcile an accepted exit before allowing another order for the same shares."""
from decimal import Decimal
from math import isfinite

from .automatic_buy_receipts import (
    OrderHistorySource, OriginalOrderHistory, RequestedQuantityHistory, _order_time, _valid_fill,
)
from .automatic_order_types import AutomaticOrderBlock
from .brokers.common import BrokerRequestError
from .live_authorization import broker_authorization_digest
from .market_hours import EASTERN
from .trading_session_store import SessionStoreError


def _original(row):
    return not isinstance(row, OriginalOrderHistory) or row.is_original_order


def _terminal_order(receipt, history, now):
    matches = []
    for row in history:
        if (not _original(row) or (row.order_id, row.symbol, row.side) !=
                (receipt.order_id, receipt.symbol, "sell")):
            continue
        stamp = _order_time(row)
        if stamp is None:
            return None
        if stamp.astimezone(EASTERN).date().isoformat() == receipt.market_date:
            if stamp > now:
                return None
            matches.append(row)
    if len(matches) != 1:
        return None
    row = matches[0]
    if (not _valid_fill(row) or row.quantity != receipt.planned_quantity or
            (isinstance(row, RequestedQuantityHistory) and not row.requested_quantity_known)):
        return None
    status = getattr(row, "status", "")
    if status in ("canceled", "cancelled", "expired") or (status == "rejected" and not row.filled_quantity):
        return row
    return row if status == "filled" and row.filled_quantity == row.quantity else None


def _reflected(receipt, sale, position, history, now):
    if sale.filled_quantity == 0:
        return True
    visible = position.qty if position is not None else 0
    if not isfinite(visible) or visible < 0:
        return False
    expected = Decimal(str(receipt.initial_position_qty)) - Decimal(str(sale.filled_quantity))
    visible = Decimal(str(visible))
    sale_time = _order_time(sale)
    seen = set()
    for row in history:
        if row is sale or row.symbol != receipt.symbol or not _original(row):
            continue
        if not _valid_fill(row):
            return False
        if not row.filled_quantity:
            continue
        stamp = _order_time(row)
        if stamp is None or stamp > now or stamp == sale_time:
            return False
        if stamp < sale_time:
            continue
        identity = (row.order_id, stamp.astimezone(EASTERN).date())
        if identity in seen:
            return False
        seen.add(identity)
        signed_fill = Decimal(str(row.filled_quantity))
        expected += signed_fill if row.side == "buy" else -signed_fill
    return visible == expected


def automatic_sell_receipt_block(engine, order, positions=None):
    try:
        return _reconcile(engine, order, positions)
    except (BrokerRequestError, OSError):
        return AutomaticOrderBlock("automatic_sell_receipt_reconciliation_pending")
    except SessionStoreError:
        return AutomaticOrderBlock("automatic_order_reconciliation_unavailable", terminal=True)


def _reconcile(engine, order, positions):
    store = engine.automatic_order_guard.session_store
    for digest, receipt in store.load_sell_receipts():
        if receipt.symbol != order.symbol:
            continue
        pending = AutomaticOrderBlock("automatic_sell_receipt_reconciliation_pending")
        if (receipt.account_digest != broker_authorization_digest(engine.config) or not receipt.order_id
                or not isinstance(engine.broker, OrderHistorySource)):
            return pending
        now = engine._clock()
        until = now.astimezone(EASTERN).date().isoformat()
        if until < receipt.market_date:
            return pending
        history = engine.broker.list_order_history(receipt.market_date.replace("-", ""), until.replace("-", ""))
        row = _terminal_order(receipt, history, now)
        if row is None:
            return pending
        if positions is None:
            positions = engine._load_positions(refresh=True)
        if not _reflected(receipt, row, positions.get(receipt.symbol), history, now):
            return pending
        store.resolve_sell_receipt(digest)
    return None
