"""Read-only confirmation of a cash-screen candidate at its current ask."""
from dataclasses import replace
from math import isfinite

from .brokers.common import BrokerRequestError


def screen_denies_buy(value):
    # The provider examples name e_ordyn but do not define a numeric enum.
    # Unrecognized codes (including blank/0) require an account query; they
    # are neither permission to buy nor evidence of a broker rejection.
    return str(value or '').strip().upper() in {
        'N', 'NO', '매매불가', '매수불가', '거래불가', '매매 불가', '매수 불가', '거래 불가',
    }


def check_buy_capacity(market, account, symbol, ask, one_share_cash):
    read = getattr(market, 'get_overseas_buy_capacity', None)
    if not callable(read):
        raise BrokerRequestError('buy_capacity_reader_unavailable')
    deadline_check = getattr(market, '_check', None)
    if callable(deadline_check):
        deadline_check()
    raw = read(symbol, ask)
    if not isinstance(raw, dict):
        raise BrokerRequestError('buy_capacity_response_invalid')
    values = []
    for field in ('available_amount', 'available_quantity'):
        value = raw.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
            raise BrokerRequestError('buy_capacity_field_missing_or_invalid')
        values.append(value)
    amount, quantity = values
    available = min(account.cash, account.buying_power, amount)
    # Preserve deposited cash for the reserve calculation. Symbol capacity is
    # an additional ceiling, not a withdrawal from the account.
    return replace(account, buying_power=available), {
        'source': 'kis_inquire_psamount', 'available_amount': amount,
        'available_quantity': quantity, 'deposited_cash_ceiling': available,
        'one_share_cash': one_share_cash,
        'one_share_affordable': quantity >= 1 and available + 1e-9 >= one_share_cash,
    }
