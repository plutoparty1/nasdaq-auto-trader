"""Exercise the real production read-only transport used by the apply preflight."""
from types import SimpleNamespace
from dataclasses import replace
from urllib.parse import urlsplit
from urllib.request import Request

import pytest

from nasdaq_auto_trader.broker import KISCredentials
from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.brokers.kis_client import KISClient
from nasdaq_auto_trader.brokers.kis_cash_universe import SEARCH_PATH, SEARCH_TR_ID
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.live_canary_preflight import KISPreflightTransportClient
from nasdaq_auto_trader.production_checks import ProductionReadOnlyClient, make_client


def test_apply_preflight_factory_can_search_complete_cash_universe(tmp_path, monkeypatch):
    base = AppConfig()
    config = replace(base, kis=replace(base.kis, app_key='fixture', app_secret='fixture', account_no='00000000'))
    runtime = SimpleNamespace(config=config, token_cache=tmp_path/'token.json', original_data=tmp_path)
    client = make_client(runtime, read_only=True)
    assert isinstance(client, ProductionReadOnlyClient)
    monkeypatch.setattr(client, '_ensure_token', lambda: None)
    client._access_token = 'offline-fixture'
    wire_calls = []

    def fake_wire(self, request, label):
        wire_calls.append((request.get_method(), urlsplit(request.full_url).path, request.get_header('Tr_id')))
        return {'output1': {'trec': '2'}, 'output2': [
            {'symb': 'CCC', 'last': '7.62', 'tvol': '1000', 'e_ordyn': '1'},
            {'symb': 'OTHER', 'last': '8.00', 'tvol': '1000', 'e_ordyn': '1'},
        ]}

    monkeypatch.setattr(KISClient, '_open_json', fake_wire)
    rows = client.get_cash_price_universe({'CCC'}, 62.8)
    assert [row['symbol'] for row in rows] == ['CCC']
    assert wire_calls == [('GET', SEARCH_PATH, SEARCH_TR_ID)]


@pytest.mark.parametrize('method,path', [
    ('POST', SEARCH_PATH), ('PUT', SEARCH_PATH), ('DELETE', SEARCH_PATH),
    ('PATCH', SEARCH_PATH), ('POST', '/uapi/overseas-stock/v1/trading/order'),
    ('GET', '/uapi/overseas-stock/v1/trading/order'),
    ('POST', '/uapi/overseas-stock/v1/trading/order-rvsecncl'),
    ('POST', '/uapi/overseas-stock/v1/trading/order-resv'),
    ('GET', SEARCH_PATH+'/unexpected'), ('GET', '/unknown'),
])
def test_readonly_cash_search_does_not_authorize_writes_or_other_routes(method, path, monkeypatch):
    reached = []
    monkeypatch.setattr(KISClient, '_open_json', lambda *args: reached.append(True) or {})
    client = ProductionReadOnlyClient(KISCredentials('fixture', 'fixture', '00000000'))
    with pytest.raises(BrokerRequestError, match='preflight_transport_not_allowed'):
        client._open_json(Request('https://example.invalid'+path, method=method), 'fixture')
    assert reached == []


def test_canary_account_only_transport_is_not_widened_for_cash_search(monkeypatch):
    reached = []
    monkeypatch.setattr(KISClient, '_open_json', lambda *args: reached.append(True) or {})
    client = KISPreflightTransportClient(KISCredentials('fixture', 'fixture', '00000000'))
    with pytest.raises(BrokerRequestError, match='preflight_transport_not_allowed'):
        client._open_json(Request('https://example.invalid'+SEARCH_PATH), 'fixture')
    assert reached == []
