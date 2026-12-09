from dataclasses import replace
from types import SimpleNamespace
import json

import pytest

import nasdaq_auto_trader.automatic_selection as selection
from nasdaq_auto_trader.automatic_selection_production import prepare_production_automatic_selection
from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.brokers.kis_cash_universe import KISCashUniverseMixin, PRICE_UNIT
from nasdaq_auto_trader.models import AccountSnapshot, Position
from nasdaq_auto_trader.pocket_market import CachedMarket
from nasdaq_auto_trader.pocket_policy import BudgetRiskManager, PocketSettings
from nasdaq_auto_trader.quant_data.universe_snapshot import load_default_universe
from tests.test_automatic_entry_eligibility import price_bars, selection_request

__all__ = ['selection_request']


class PriceSearch(KISCashUniverseMixin):
    credentials = SimpleNamespace(price_exchange_code='NAS', order_exchange_code='NASD')

    def __init__(self, rows, cap=100):
        self.rows, self.cap, self.calls = rows, cap, []

    def _request(self, method, path, *, tr_id, params):
        assert method == 'GET'
        assert path.endswith('/inquire-search')
        assert tr_id == 'HHDFS76410000'
        self.calls.append(params)
        low, high = float(params['CO_ST_PRICECUR']), float(params['CO_EN_PRICECUR'])
        matches = [row for row in self.rows if low <= float(row['last']) <= high]
        return {'output1': {'trec': str(len(matches))}, 'output2': matches[:self.cap]}


def test_price_search_collects_all_truncated_ranges_beyond_ranking_cap():
    rows = [{'symb': 'S'+str(i), 'last': str(1+i/100), 'tvol': '100', 'e_ordyn': '1'} for i in range(300)]
    client = PriceSearch(rows)
    result = client.get_cash_price_universe({row['symb'] for row in rows}, 10)
    assert len(result) == 300
    assert len(client.calls) > 1
    assert len({row['symbol'] for row in result}) == 300


def test_price_search_intersects_approved_membership_and_cash_ceiling():
    client = PriceSearch([{'symb': 'AAPL', 'last': '5', 'e_ordyn': '1'},
                          {'symb': 'OTHER', 'last': '5', 'e_ordyn': '1'},
                          {'symb': 'MSFT', 'last': '100', 'e_ordyn': '1'}])
    assert [row['symbol'] for row in client.get_cash_price_universe({'AAPL', 'MSFT'}, 6)] == ['AAPL']


@pytest.mark.parametrize('payload,reason', [
    ({'output1': {}, 'output2': []}, 'total_missing'),
    ({'output1': {'trec': '0'}, 'output2': [{'symb':'A','last':'1'}]}, 'count_invalid'),
    ({'output1': {'trec': '1'}, 'output2': [{'symb':'A','last':'NaN'}]}, 'row_invalid'),
    ({'output1': {'trec': '1'}, 'output2': [{'symb':'A','last':'99'}]}, 'row_invalid'),
    ({'output1': {'trec': '2'}, 'output2': [{'symb':'A','last':'1'},{'symb':'A','last':'1'}]}, 'row_invalid'),
])
def test_incomplete_or_malformed_search_never_claims_full_universe(payload, reason):
    client = PriceSearch([])
    client._request = lambda *args, **kwargs: payload
    with pytest.raises(BrokerRequestError, match=reason):
        client.get_cash_price_universe({'A'}, 10)


def test_saturated_single_price_is_blocked_instead_of_silently_truncated():
    client = PriceSearch([{'symb': str(i), 'last': str(PRICE_UNIT)} for i in range(101)])
    with pytest.raises(BrokerRequestError, match='single_price'):
        client.get_cash_price_universe({'0'}, float(PRICE_UNIT))


class MarketClient:
    def __init__(self, symbols, asks=None):
        self.symbols, self.asks, self.events = symbols, asks or {}, []

    def get_cash_price_universe(self, universe, max_price):
        self.events.append(('screen', max_price))
        return [{'symbol': s, 'price': 5.5, 'volume': 1000000, 'broker_tradeable': '1'} for s in self.symbols if s in universe]

    def get_best_quote(self, symbol):
        self.events.append(('quote', symbol))
        ask = self.asks.get(symbol, 5.5)
        return {'bp': ask-.01, 'ap': ask}

    def get_overseas_buy_capacity(self, symbol, order_price):
        self.events.append(('capacity', symbol))
        return {'available_amount': 62.8, 'available_quantity': 11}

    def get_stock_bars(self, symbols, *args):
        self.events.append(('bars', symbols[0]))
        return {s: price_bars(s, [3.3+i*.01 for i in range(220)]) for s in symbols}

    def get_liquid_overseas_symbols(self, *args, **kwargs):
        raise AssertionError('Cash-first selection must not depend on the liquidity leaders')


def request_for(selection_request, monkeypatch, symbols, asks=None, batch=60):
    snapshot = replace(load_default_universe(), universe_id='nasdaq_all', effective_date=selection_request.now.date())
    monkeypatch.setattr(selection, 'load_default_universe', lambda: snapshot)
    spec_path = selection_request.paths.spec_dir / 'auto-v1.json'
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    spec['position_sizing']['max_single_position_pct'] = .3
    spec['position_sizing']['risk_per_trade_pct'] = .01
    spec_path.write_text(json.dumps(spec), encoding='utf-8')
    selection_request.paths.ai_config_path.write_text(json.dumps({
        'max_single_position_pct': .3, 'max_total_exposure_pct': .3,
        'max_order_notional': 18}), encoding='utf-8')
    client = MarketClient(symbols, asks)
    settings = PocketSettings()
    market = CachedMarket(client, settings, 20)
    market.start_cycle()
    config = replace(selection_request.config, mode='paper', broker='kis',
                     strategy=replace(selection_request.config.strategy, stop_loss_pct=.03),
                     risk=replace(selection_request.config.risk, order_qty=None, min_order_notional=1,
                                  integer_quantity_enabled=True, max_position_pct=.3,
                                  max_total_exposure_pct=.3, max_order_notional=18,
                                  estimated_roundtrip_minimum_cost_usd=.12))
    context = selection.EntryEligibilityContext(AccountSnapshot(62.8, 62.8, 62.8), {},
        risk_factory=lambda risk: BudgetRiskManager(risk, settings))
    return replace(selection_request, market_data=market, config=config,
                   entry_context=context, shortlist_limit=batch), client


def test_all_cash_candidates_listed_before_signals_and_quotes_precede_history(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL', 'MSFT'])
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == 'selected', result.report.warnings
    report = request.market_data.cash_universe_report
    assert report['cash_affordable_count'] == 2
    assert {row['symbol'] for row in report['rows']} == {'AAPL', 'MSFT'}
    assert client.events.index(('quote', 'MSFT')) < client.events.index(('bars', 'MSFT'))
    assert result.report.selected_symbols


def test_fresh_ask_exceeding_cash_never_loads_history_or_evaluates_signal(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'], {'AAPL': 100})
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == 'no_trade'
    assert not any(event[0] == 'bars' for event in client.events)
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'quote_exceeds_cash'


def test_fresh_ask_risk_failure_is_rechecked_before_signal(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'], {'AAPL': 19})
    result = selection.prepare_automatic_selection(request)
    assert result.report.selected_symbols == ()
    assert not any(event[0] == 'bars' for event in client.events)
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'risk_or_budget_at_ask'


def test_cash_list_is_not_truncated_and_evaluation_rotates_past_sixty(selection_request, monkeypatch):
    members = [item.symbol for item in load_default_universe().symbols][:65]
    request, _ = request_for(selection_request, monkeypatch, members)
    selection.prepare_automatic_selection(request)
    report = request.market_data.cash_universe_report
    first = set(report['batch_symbols'])
    assert report['cash_affordable_count'] == 65 and len(first) == 60
    selection.prepare_automatic_selection(request)
    report = request.market_data.cash_universe_report
    assert first | set(report['batch_symbols']) == set(members)
    assert report['evaluated_in_pass'] == 65


def test_cash_reduction_reprojects_cached_prices_and_blocks_new_buys(selection_request, monkeypatch):
    request, _ = request_for(selection_request, monkeypatch, ['AAPL'])
    selection.prepare_automatic_selection(request)
    request = replace(request, entry_context=replace(request.entry_context, account=AccountSnapshot(1, 62.8, 1)))
    result = selection.prepare_automatic_selection(request)
    assert result.report.selected_symbols == ()
    assert request.market_data.cash_universe_report['cash_affordable_count'] == 0


def test_affordable_but_no_buy_signal_is_never_forced(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    client.get_stock_bars = lambda symbols, *args: {'AAPL': price_bars('AAPL', [10.]*180+[5.]*40)}
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == 'no_trade' and not result.report.selected_symbols
    assert 'below_long_regime' in request.market_data.cash_universe_report['rows'][0]['reason']


def test_price_screen_failure_clears_previous_success_and_blocks(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    selection.prepare_automatic_selection(request)
    request.market_data.cash_screen_cache = None
    def fail(*args):
        raise BrokerRequestError('cash_screen_incomplete_request_limit')
    client.get_cash_price_universe = fail
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == 'blocked'
    assert not request.market_data.cash_universe_report['screen_complete']
    assert request.market_data.cash_universe_report['rows'] == []


def test_cash_evaluation_audit_retains_per_symbol_reasons(selection_request, monkeypatch):
    request, _ = request_for(selection_request, monkeypatch, ['AAPL'])
    prepare_production_automatic_selection(request)
    text = request.paths.audit_log_path.read_text(encoding='utf-8')
    assert 'cash_universe_evaluated' in text and 'evaluated_rows' in text
    assert 'AAPL' in text


def test_existing_portfolio_exposure_excludes_buys_before_history(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    request = replace(request, entry_context=replace(request.entry_context,
        positions={'HELD': Position('HELD', 3, 20, 6)}))
    result = selection.prepare_automatic_selection(request)
    assert result.report.selected_symbols == ()
    assert request.market_data.cash_universe_report['rows'][0]['reason'] == 'risk_or_budget'
    assert not any(event[0] == 'bars' for event in client.events)


def test_real_engine_factory_ignoring_config_does_not_bypass_stricter_limits(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    manager = request.entry_context.risk_factory(request.config.risk)
    request = replace(request, entry_context=replace(request.entry_context,
        risk_factory=lambda ignored: manager))
    limits_path = request.paths.ai_config_path
    limits = json.loads(limits_path.read_text(encoding='utf-8'))
    limits['max_single_position_pct'] = .05
    limits_path.write_text(json.dumps(limits), encoding='utf-8')
    result = selection.prepare_automatic_selection(request)
    assert result.report.selected_symbols == ()
    assert not any(event[0] == 'bars' for event in client.events)


def test_fee_inclusive_cash_list_respects_buying_power_without_signal(selection_request, monkeypatch):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    request = replace(request, entry_context=replace(request.entry_context,
        account=AccountSnapshot(62.8, 62.8, 5.55)))
    selection.prepare_automatic_selection(request)
    assert request.market_data.cash_universe_report['cash_affordable_count'] == 0
    assert client.events == [('screen', 5.55)]


@pytest.mark.parametrize('cash', [float('nan'), float('inf'), -1])
def test_invalid_cash_blocks_before_price_search(selection_request, monkeypatch, cash):
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    request = replace(request, entry_context=replace(request.entry_context,
        account=AccountSnapshot(cash, 62.8, 62.8)))
    result = selection.prepare_automatic_selection(request)
    assert result.report.status == 'blocked'
    assert not client.events


def test_protective_sell_remains_independent_of_cash_screen(selection_request, monkeypatch, tmp_path):
    from nasdaq_auto_trader.engine import TradingEngine
    from nasdaq_auto_trader.config_settings import TradingSettings
    from tests.test_auto_symbol_engine import _AcceptedBroker, _guard
    request, client = request_for(selection_request, monkeypatch, ['AAPL'])
    client.get_cash_price_universe = lambda *args: (_ for _ in ()).throw(AssertionError('sell must not screen entries'))
    client.get_account = lambda refresh=False: AccountSnapshot(0, 5.49, 0)
    client.list_positions = lambda refresh=False: {'AAPL': Position('AAPL', 1, 5.49, 10)}
    broker = _AcceptedBroker()
    engine = TradingEngine(replace(request.config, mode='dry_run'), broker=broker,
        market_data=request.market_data, trading_settings=TradingSettings(auto_symbol_selection_enabled=True),
        strategy_artifact_paths=request.paths, automatic_order_guard=_guard(request.paths, tmp_path),
        clock=lambda: request.now)
    results = engine.run_once()
    assert any(row.get('order') and row['order'].side == 'sell' for row in results)
    assert broker.orders == []
