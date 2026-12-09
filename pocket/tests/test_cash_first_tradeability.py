"""Regress the observed all-rejected screen without granting buy permission."""
from dataclasses import replace

import pytest

import nasdaq_auto_trader.automatic_selection as selection
from nasdaq_auto_trader.brokers.common import BrokerRequestError
from tests.test_cash_first_selection import request_for, selection_request
from tests.test_automatic_entry_eligibility import price_bars

__all__ = ['selection_request']


def setup_candidate(selection_request, monkeypatch, flag=''):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    client.get_cash_price_universe = lambda *args: [
        {'symbol': 'AAPL', 'price': 5.5, 'volume': 1000000, 'broker_tradeable': flag}]

    def capacity(symbol, ask):
        client.events.append(('capacity', symbol))
        assert ask == 5.5
        return {'available_amount': 62.8, 'available_quantity': 11}

    client.get_overseas_buy_capacity = capacity
    return request, client


@pytest.mark.parametrize('flag', ['', None, '0', '2', '매매가능', 'unknown', '1', ' Y '])
def test_unknown_screen_flag_requires_positive_account_query_before_history(selection_request, monkeypatch, flag):
    request, client = setup_candidate(selection_request, monkeypatch, flag)
    result = selection.prepare_automatic_selection(request)
    assert result.report.selected_symbols == ('AAPL',), result.report.warnings
    row = request.market_data.cash_universe_report['rows'][0]
    assert row['broker_screen_flag'] == flag
    assert row['broker_check']['available_quantity'] == 11
    assert client.events.index(('quote', 'AAPL')) < client.events.index(('capacity', 'AAPL')) < client.events.index(('bars', 'AAPL'))


@pytest.mark.parametrize('flag', ['N', ' no ', '매매불가', '매수불가', '거래 불가'])
def test_explicit_screen_denial_is_preserved(selection_request, monkeypatch, flag):
    request, client = setup_candidate(selection_request, monkeypatch, flag)
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'broker_not_tradeable'
    assert not client.events


@pytest.mark.parametrize('capacity', [
    {'available_amount': 62.8, 'available_quantity': 0},
    {'available_amount': 62.8, 'available_quantity': .5},
    {'available_amount': 5.5, 'available_quantity': 1},
    {'available_amount': 0, 'available_quantity': 11},
])
def test_no_account_capacity_never_loads_history_even_with_positive_flag(selection_request, monkeypatch, capacity):
    request, client = setup_candidate(selection_request, monkeypatch, 'Y')
    client.get_overseas_buy_capacity = lambda *args: capacity
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    row = request.market_data.cash_universe_report['rows'][0]
    assert row['reason'] == 'broker_buy_capacity_insufficient' and row['plan_quantity'] == 0
    assert not any(event[0] == 'bars' for event in client.events)


@pytest.mark.parametrize('raw', [None, {}, {'available_amount': 62.8},
    {'available_amount': float('nan'), 'available_quantity': 11},
    {'available_amount': 62.8, 'available_quantity': float('inf')},
    {'available_amount': 62.8, 'available_quantity': True},
    {'available_amount': '62.8', 'available_quantity': 11}])
def test_malformed_capacity_is_unavailable_not_permission_to_buy(selection_request, monkeypatch, raw):
    request, client = setup_candidate(selection_request, monkeypatch)
    client.get_overseas_buy_capacity = lambda *args: raw
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'broker_buy_capacity_unavailable'
    assert not any(event[0] == 'bars' for event in client.events)


@pytest.mark.parametrize('error', [BrokerRequestError('fixture_denial'), OSError('fixture_timeout')])
def test_failed_account_query_stays_blocked(selection_request, monkeypatch, error):
    request, client = setup_candidate(selection_request, monkeypatch)
    def fail(*args):
        raise error
    client.get_overseas_buy_capacity = fail
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'broker_buy_capacity_unavailable'
    assert not any(event[0] == 'bars' for event in client.events)


def test_missing_account_reader_stays_blocked(selection_request, monkeypatch):
    request, client = setup_candidate(selection_request, monkeypatch)
    client.get_overseas_buy_capacity = None
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'broker_buy_capacity_unavailable'


def test_account_query_repeats_at_fresh_quote_each_cycle(selection_request, monkeypatch):
    request, client = setup_candidate(selection_request, monkeypatch)
    selection.prepare_automatic_selection(request)
    client.get_overseas_buy_capacity = lambda *args: {'available_amount': 0, 'available_quantity': 0}
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'broker_buy_capacity_insufficient'
    assert client.events.count(('quote', 'AAPL')) == 2


def test_confirmed_capacity_never_forces_a_buy_without_signal(selection_request, monkeypatch):
    request, client = setup_candidate(selection_request, monkeypatch)
    client.get_stock_bars = lambda *args: {'AAPL': price_bars('AAPL', [10.]*180 + [5.]*40)}
    result = selection.prepare_automatic_selection(request)
    assert not result.report.selected_symbols
    assert 'below_long_regime' in request.market_data.cash_universe_report['rows'][0]['reason']


def test_raw_flag_and_account_evidence_are_saved(selection_request, monkeypatch, tmp_path):
    import json
    request, client = setup_candidate(selection_request, monkeypatch, '0')
    request.market_data.cash_report_path = tmp_path/'report.json'
    selection.prepare_automatic_selection(request)
    row = json.loads(request.market_data.cash_report_path.read_text(encoding='utf-8'))['rows'][0]
    assert row['broker_screen_flag'] == '0'
    assert row['broker_check']['source'] == 'kis_inquire_psamount'
    assert row['broker_check']['one_share_affordable']
