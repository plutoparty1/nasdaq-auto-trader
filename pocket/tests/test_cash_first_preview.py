"""User handoff must prove the broker gate before any code switch."""
import importlib.util
from pathlib import Path

import pytest

from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.models import AccountSnapshot
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.risk import RiskConfig


preview_path = next(parent/'docs/cash-first-20261020/preview_cash_universe_v3.py'
                    for parent in Path(__file__).resolve().parents
                    if (parent/'docs/cash-first-20261020/preview_cash_universe_v3.py').is_file())
spec = importlib.util.spec_from_file_location('cash_preview_v3', preview_path)
preview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preview)


class Reader:
    def __init__(self, amount=62.8, quantity=11):
        self.amount, self.quantity, self.calls = amount, quantity, []

    def get_best_quote(self, symbol):
        self.calls.append(('quote', symbol))
        return {'bp': 5.49, 'ap': 5.5}

    def get_overseas_buy_capacity(self, symbol, ask):
        self.calls.append(('capacity', symbol, ask))
        return {'available_amount': self.amount, 'available_quantity': self.quantity}


def probe(reader, flag='', count=1):
    return preview.probe_capacity(reader, [
        {'symbol': 'S'+str(i), 'broker_screen_flag': flag, 'reference_price': 5.5, 'dollar_volume': 1000000}
        for i in range(count)], AccountSnapshot(62.8, 62.8, 62.8),
        RiskConfig(estimated_roundtrip_minimum_cost_usd=.12), PocketSettings())


def test_preview_verifies_unknown_flag_with_same_account_capacity_gate():
    reader = Reader()
    passed, probes = probe(reader, '0')
    assert passed and probes[0]['broker_check']['one_share_affordable']
    assert probes[0]['broker_screen_flag'] == '0'
    assert reader.calls == [('quote', 'S0'), ('capacity', 'S0', 5.5)]


@pytest.mark.parametrize('amount,quantity', [(62.8, 0), (5.5, 1), (0, 11), (62.8, .5)])
def test_preview_does_not_pass_without_fee_inclusive_one_share_capacity(amount, quantity):
    passed, probes = probe(Reader(amount, quantity))
    assert not passed and probes[0]['status'] == 'broker_capacity_insufficient'


def test_preview_failure_does_not_claim_compatibility():
    reader = Reader()
    def fail(*args):
        raise BrokerRequestError('fixture_unavailable')
    reader.get_overseas_buy_capacity = fail
    passed, probes = probe(reader)
    assert not passed and probes[0]['status'] == 'broker_read_unavailable'


def test_preview_keeps_explicit_screen_denial_and_caps_requests():
    reader = Reader()
    assert probe(reader, 'N') == (False, [])
    assert not reader.calls
    reader = Reader(quantity=0)
    passed, probes = probe(reader, count=20)
    assert not passed and len(probes) == 10 and len(reader.calls) == 20
