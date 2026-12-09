from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.brokers.kis_client import KISClient
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.production_checks import make_client


def reader_for(tmp_path, monkeypatch, output):
    base = AppConfig()
    config = replace(base, kis=replace(base.kis, app_key='fixture', app_secret='fixture', account_no='00000000'))
    client = make_client(SimpleNamespace(config=config, token_cache=tmp_path/'token', original_data=tmp_path), read_only=True)
    monkeypatch.setattr(client, '_ensure_token', lambda: None)
    client._access_token = 'offline-fixture'
    calls = []
    def wire(self, request, label):
        calls.append((request.get_method(), urlsplit(request.full_url).path,
                      request.get_header('Tr_id'), parse_qs(urlsplit(request.full_url).query)))
        return {'output': output}
    monkeypatch.setattr(KISClient, '_open_json', wire)
    return client, calls


def test_capacity_uses_real_readonly_factory_transport_and_symbol_price(tmp_path, monkeypatch):
    client, calls = reader_for(tmp_path, monkeypatch, {'tr_crcy_cd':'USD', 'ovrs_ord_psbl_amt':'62.80', 'max_ord_psbl_qty':'8'})
    assert client.get_overseas_buy_capacity('CCC', 7.62) == {
        'source':'kis_inquire_psamount', 'available_amount':62.8, 'available_quantity':8}
    assert calls[0][:3] == ('GET', '/uapi/overseas-stock/v1/trading/inquire-psamount', 'TTTS3007R')
    assert calls[0][3]['ITEM_CD'] == ['CCC']
    assert float(calls[0][3]['OVRS_ORD_UNPR'][0]) == 7.62


@pytest.mark.parametrize('output', [
    {}, [], [{'ovrs_ord_psbl_amt':'62.8'}],
    {'ovrs_ord_psbl_amt':'62.8'},
    {'ovrs_ord_psbl_amt':'62.8', 'max_ord_psbl_qty':'NaN'},
    {'ovrs_ord_psbl_amt':'Infinity', 'max_ord_psbl_qty':'1'},
    {'ovrs_ord_psbl_amt':True, 'max_ord_psbl_qty':'1'},
    {'ovrs_ord_psbl_amt':'-1', 'max_ord_psbl_qty':'1'},
    {'echm_af_ord_psbl_amt':'500', 'echm_af_ord_psbl_qty':'100'},
    {'tr_crcy_cd':'KRW', 'ovrs_ord_psbl_amt':'1000', 'max_ord_psbl_qty':'100'},
    {'ovrs_ord_psbl_amt':'62.8', 'max_ord_psbl_qty':'bad', 'ord_psbl_qty':'10'},
])
def test_missing_malformed_or_fx_only_capacity_is_not_accepted(tmp_path, monkeypatch, output):
    client, calls = reader_for(tmp_path, monkeypatch, output)
    with pytest.raises(BrokerRequestError, match='buy_capacity_'):
        client.get_overseas_buy_capacity('CCC', 7.62)
    assert len(calls) == 1


def test_zero_quantity_not_replaced_by_fx_quantity(tmp_path, monkeypatch):
    client, _ = reader_for(tmp_path, monkeypatch, {'ovrs_ord_psbl_amt':'62.8', 'max_ord_psbl_qty':'0', 'echm_af_ord_psbl_qty':'50'})
    assert client.get_overseas_buy_capacity('CCC', 7.62)['available_quantity'] == 0


@pytest.mark.parametrize('price', [0, -1, float('nan'), float('inf')])
def test_invalid_ask_never_reaches_transport(tmp_path, monkeypatch, price):
    client, calls = reader_for(tmp_path, monkeypatch, {})
    with pytest.raises(BrokerRequestError, match='price_invalid'):
        client.get_overseas_buy_capacity('CCC', price)
    assert not calls
