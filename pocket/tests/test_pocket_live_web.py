from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_live import LiveWebService, decision_view
from nasdaq_auto_trader.pocket_policy import BudgetRiskManager, PocketSettings
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.risk import RiskConfig
from nasdaq_auto_trader.web import PocketHTTPServer

NOW = datetime(2026, 10, 16, 15, tzinfo=UTC)


@pytest.mark.parametrize("budget", [80000, 85000, 90000])
@pytest.mark.parametrize("price", [2, 5, 6, 12, 19.99, 40, 150])
def test_live_sizing_uses_actual_cash_capital_regardless_of_legacy_krw_budget(budget, price):
    settings = PocketSettings(budget_krw=budget)
    risk = RiskConfig(integer_quantity_enabled=True, min_order_notional=50, max_position_pct=.3,
        risk_per_trade_pct=.01, estimated_roundtrip_cost_pct=.005)
    manager = BudgetRiskManager(risk, settings)
    account = AccountSnapshot(100000,100000,100000)
    order = manager.build_order(TradeDecision("TEST", "buy", 7, price, [], price*.03), account, None, price)
    if price < 5 or price > 20:
        assert order is None
    if order:
        assert order.qty == int(order.qty)
        assert order.qty*price <= account.equity*.3
        assert order.qty*(price*.03+price*.005) <= account.equity*.01


def test_live_minimum_fees_cannot_be_ignored_and_sells_remain_available():
    risk = RiskConfig(estimated_roundtrip_minimum_cost_usd=2, max_position_pct=.3)
    manager = BudgetRiskManager(risk,PocketSettings())
    assert manager.build_order(TradeDecision("TEST","buy",8,5,[],.15),AccountSnapshot(100,100,100),None,5) is None
    sell = manager.build_order(TradeDecision("TEST","sell",99,1),AccountSnapshot(0,3,0),Position("TEST",3,3,5),1)
    assert sell.qty == 3


@pytest.mark.parametrize("field,value", [("budget_krw",float("nan")),("fx_krw",0),
    ("goal_krw",True),("profile","paper"),("commission_pct",float("inf"))])
def test_invalid_policy_rejected(field,value):
    with pytest.raises(ValueError):
        PocketSettings.parse({field:value})


def test_persistent_attempts_and_account_isolation(tmp_path):
    store=PocketStore(tmp_path)
    assert store.claim_buy("a","2026-10-16","A",NOW)
    assert not store.claim_buy("a","2026-10-16","A",NOW)
    assert store.claim_buy("a","2026-10-16","B",NOW)
    restarted=PocketStore(tmp_path)
    assert not restarted.claim_buy("a","2026-10-16","C",NOW)
    assert restarted.claim_buy("b","2026-10-16","C",NOW)
    assert restarted.claim_buy("a","2026-10-17","C",NOW+timedelta(days=1))


def test_loss_and_30_day_halts_never_reset_on_restart_or_price_recovery(tmp_path):
    store=PocketStore(tmp_path)
    store.observe("a",AccountSnapshot(60,60,60),NOW)
    assert store.loss_block("a",58,60,NOW)=="pocket_loss_or_period_limit"
    assert PocketStore(tmp_path).loss_block("a",65,60,NOW)=="pocket_loss_or_period_limit"
    assert store.loss_block("a",65,60,NOW+timedelta(days=31))=="pocket_loss_or_period_limit"
    assert store.loss_block("unknown",100,60,NOW)=="account_baseline_required"


def test_no_connection_has_no_synthetic_money_or_fills(tmp_path):
    service=LiveWebService(tmp_path)
    state=service.status()
    assert state["equity_usd"] is None
    assert state["cash_usd"] is None
    assert state["positions"] == state["trades"] == []
    assert state["on"] is False
    with pytest.raises(ValueError):
        service.prepare_on()
    with pytest.raises(ValueError):
        service.turn_on("fake",True)
    service.configure({"budget_krw":90000})
    assert service.status()["on"] is False


def test_decision_view_reads_actual_engine_decision_and_broker_outcome():
    result = {'symbol':'TEST', 'decision':TradeDecision('TEST','buy',7,6,['sma_trend']),
              'response':{'status':'blocked','reason':'pocket_budget_exceeded'}}
    shown = decision_view(result)
    assert shown['action'] == 'buy'
    assert shown['status'] == 'blocked'
    assert '예산' in shown['explanation']
    result['response'] = {'status':'accepted','id':'synthetic-order'}
    shown = decision_view(result)
    assert shown['status'] == 'submitted'
    assert '체결 여부' in shown['explanation']


def test_off_blocks_submission_before_waiting_for_shutdown(tmp_path):
    web=LiveWebService(tmp_path)
    sequence=[]
    gate=SimpleNamespace(set_submission_enabled=lambda value:sequence.append(('submission',value)),
                         set_entries_enabled=lambda value:sequence.append(('entries',value)))
    service=SimpleNamespace(gate=gate,shutdown=lambda:sequence.append(('shutdown',True)))
    web.service=service
    web.status=lambda:{'on':False}
    assert web.turn_off()=={'on':False}
    assert sequence==[('submission',False),('entries',False),('shutdown',True)]


def test_on_requires_review_digest_and_explicit_click(tmp_path):
    from nasdaq_auto_trader.pocket_schedule import RecurringOperation
    web=LiveWebService(tmp_path)
    calls=[]
    web.service=SimpleNamespace(prepare_start=lambda:calls.append('review') or {
        'binding':{'test':'isolated'},'blockers':[],'account':{'equity':60}})
    web.account=AccountSnapshot(60,60,60);web.account_id='isolated'
    web.schedule=RecurringOperation(tmp_path/'consent.json',web.service)
    web.review={'review_digest':'known','status':'ready_for_explicit_approval','blockers':[],
                'binding':{'test':'isolated'}}
    web.status=lambda:{'on':False,'armed':web.schedule.status()['enabled']}
    for digest,accepted in [('wrong',True),('known',False),('known','true')]:
        with pytest.raises(ValueError):
            web.turn_on(digest,accepted)
    assert not calls
    assert web.turn_on('known',True)['armed'] is True
    assert len(calls)==1


def test_expired_authorization_stops_controller_without_another_cycle(tmp_path):
    web = LiveWebService(tmp_path)
    calls = []
    web.service = SimpleNamespace(
        status=lambda: {'authorization_warning': 'expired'},
        gate=SimpleNamespace(set_submission_enabled=lambda value: calls.append(('submission', value))),
        shutdown=lambda: calls.append(('shutdown', True)),
        controller=SimpleNamespace(is_due=lambda: True,
                                   run_operating_cycle=lambda: calls.append(('cycle', True))))
    web.tick()
    assert calls == [('submission', False), ('shutdown', True)]


def test_order_budget_gate_checks_fresh_portfolio_pending_fees_and_attempts(tmp_path,monkeypatch):
    web=LiveWebService(tmp_path)
    settings=PocketSettings()
    web.settings=lambda:settings
    web.account_id='account'
    web._original_order_check=lambda order:''
    from nasdaq_auto_trader.config import AppConfig
    from nasdaq_auto_trader.config_settings import TradingSettings
    web.service=SimpleNamespace(runtime=SimpleNamespace(config=AppConfig(risk=RiskConfig(
        max_position_pct=.30,max_total_exposure_pct=.30,min_order_notional=0)),settings=TradingSettings()))
    web.store.observe('account',AccountSnapshot(60,60,60),datetime.now(UTC))
    client=SimpleNamespace(get_account=lambda **kw:AccountSnapshot(60,60,60),
        list_positions=lambda **kw:{},list_open_orders=lambda:(),
        get_overseas_buy_capacity=lambda symbol,price:{'available_amount':60,'available_quantity':10})
    monkeypatch.setattr('nasdaq_auto_trader.production_checks.make_client',lambda *a,**kw:client)
    monkeypatch.setattr('nasdaq_auto_trader.production_fees.load_fee_schedule',lambda _:SimpleNamespace(commission_rate=.0025,minimum_fee_usd=0))
    assert web._order_check(OrderRequest('A','buy',type='limit',qty=1,limit_price=6))==''
    assert web._order_check(OrderRequest('A','buy',type='limit',qty=1,limit_price=6))==''
    assert web._reserve_attempt(OrderRequest('A','buy',type='limit',qty=1,limit_price=6))==''
    assert web._reserve_attempt(OrderRequest('A','buy',type='limit',qty=1,limit_price=6))=='pocket_daily_attempt_limit'
    assert web._order_check(OrderRequest('B','buy',type='limit',qty=20,limit_price=6))=='pocket_budget_exceeded'
    assert web._order_check(OrderRequest('B','buy',type='limit',qty=.5,limit_price=6))=='pocket_price_or_quantity'
    client.list_open_orders=lambda:(object(),)
    assert web._order_check(OrderRequest('B','buy',type='limit',qty=1,limit_price=6))=='pocket_pending_orders'
    assert web._order_check(OrderRequest('A','sell',qty=1))==''


def test_live_http_requires_csrf_and_has_no_simulation_routes(tmp_path):
    web=LiveWebService(tmp_path)
    server=PocketHTTPServer(('127.0.0.1',0),web)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    def call(method,path,data=None,headers=None):
        connection=http.client.HTTPConnection('127.0.0.1',server.server_address[1])
        connection.request(method,path,json.dumps(data) if data is not None else None,headers or {})
        response=connection.getresponse()
        result=(response.status,response.read(),dict(response.getheaders()))
        connection.close()
        return result
    headers={'Content-Type':'application/json','X-Pocket-Token':server.token}
    try:
        assert call('GET','/')[0]==200
        assert call('GET','/.env')[0]==404
        assert call('GET','/demo.js')[0]==404
        assert call('GET','/runtime.js',headers={'Sec-Fetch-Site':'cross-site'})[0]==403
        assert call('GET','/api/state',headers={'Host':'evil.example'})[0]==403
        assert call('POST','/api/confirm',{})[0]==403
        assert call('POST','/api/off',{},dict(headers,Origin='https://evil.example'))[0]==403
        assert call('POST','/api/start',{},headers)[0]==400
        assert call('POST','/api/close',{},headers)[0]==404
        assert call('POST','/api/settings',{'budget_krw':float('nan')},headers)[0]==400
        assert call('POST','/api/off',{},headers)[0]==200
        assert json.loads(call('GET','/api/state')[1])['cash_usd'] is None
        assert call('GET','/api/export')[1].startswith(b'\xef\xbb\xbf')
    finally:
        server.shutdown()
        server.server_close()


def test_full_submission_checks_twice_but_reserves_only_once(tmp_path):
    from nasdaq_auto_trader.config import AppConfig
    from nasdaq_auto_trader.engine_orders import EngineOrderMixin
    from nasdaq_auto_trader.production_authorization import ProductionOrderGate

    web = LiveWebService(tmp_path)
    web.account_id = 'isolated-account'
    web.settings=lambda:PocketSettings()
    from nasdaq_auto_trader.config_settings import TradingSettings
    web.service=SimpleNamespace(runtime=SimpleNamespace(settings=TradingSettings()))
    checked, submitted = [], []
    gate = ProductionOrderGate(tmp_path/'python', tmp_path/'receipt', None,
        order_checker=lambda order: checked.append(order.symbol) or '',
        submission_checker=web._reserve_attempt)
    # Other tests exercise signed approvals; this isolates the complete submission path.
    gate.reason = lambda *args: ''
    gate.set_submission_enabled(True)
    broker = SimpleNamespace(submit_order=lambda order: submitted.append(order) or {'status':'accepted','id':str(len(submitted))})
    engine = SimpleNamespace(config=AppConfig(mode='live', allow_live_trading=True, regular_market_hours_only=False),
        trading_settings=None, live_order_confirmation=True, production_order_gate=gate,
        _clock=lambda:NOW, broker=broker)
    def submit(symbol):
        return EngineOrderMixin._submit_or_block_order(engine, OrderRequest(symbol,'buy',type='limit',qty=1,limit_price=6))
    assert submit('A')['status'] == 'accepted'
    assert checked == ['A', 'A']
    assert submit('A')['reason'] == 'pocket_daily_attempt_limit'
    assert submit('B')['status'] == 'accepted'
    assert submit('C')['reason'] == 'pocket_daily_attempt_limit'
    assert [order.symbol for order in submitted] == ['A', 'B']


def test_off_during_final_read_prevents_submission_and_attempt_reservation(tmp_path):
    from nasdaq_auto_trader.config import AppConfig
    from nasdaq_auto_trader.engine_orders import EngineOrderMixin
    from nasdaq_auto_trader.production_authorization import ProductionOrderGate

    calls = []
    gate = ProductionOrderGate(tmp_path/'python', tmp_path/'receipt', None,
        submission_checker=lambda order: calls.append('reserved') or '')
    gate.reason = lambda *args: ''
    def checker(order):
        calls.append('read')
        if len(calls) == 2:
            gate.set_submission_enabled(False)
        return ''
    gate.order_checker = checker
    gate.set_submission_enabled(True)
    engine = SimpleNamespace(config=AppConfig(mode='live',allow_live_trading=True,regular_market_hours_only=False),
        trading_settings=None,live_order_confirmation=True,production_order_gate=gate,
        _clock=lambda:NOW,broker=SimpleNamespace(submit_order=lambda order:pytest.fail('order sent after off')))
    result = EngineOrderMixin._submit_or_block_order(engine, OrderRequest('A','buy',qty=1,limit_price=6))
    assert result['reason'] == 'production_start_required'
    assert calls == ['read', 'read']
