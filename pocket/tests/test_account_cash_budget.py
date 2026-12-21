from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import math
import pytest

from nasdaq_auto_trader.account_budget import AccountBudget
from nasdaq_auto_trader.automatic_risk import CycleReservationLedger
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_policy import PocketSettings, BudgetRiskManager
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.risk import RiskConfig

RISK=RiskConfig(integer_quantity_enabled=True, max_position_pct=.30,
    max_total_exposure_pct=.30, risk_per_trade_pct=.01,
    max_order_notional=35, min_order_notional=1,
    estimated_roundtrip_cost_pct=.008, estimated_roundtrip_minimum_cost_usd=.11)
BUY=TradeDecision('TEST','buy',8,6,[],.18)
NOW=datetime(2026,10,23,15,tzinfo=timezone.utc)


@pytest.mark.parametrize('legacy_budget,fx,fx_fee',[(10000,500,0),(85000,1400,.25),(1000000,3000,5)])
def test_krw_budget_and_fx_never_fund_or_cap_live_buys(legacy_budget,fx,fx_fee):
    settings=PocketSettings(budget_krw=legacy_budget,fx_krw=fx,fx_fee_pct=fx_fee)
    manager=BudgetRiskManager(RISK,settings)
    account=AccountSnapshot(200,200,200)
    order=manager.build_order(BUY,account,None,6)
    assert order is not None and order.qty==5
    assert settings.capital_for(account)==200


def test_capital_stays_stable_when_cash_becomes_owned_shares():
    settings=PocketSettings()
    before=AccountSnapshot(100,100,100)
    after=AccountSnapshot(80,100,80)
    assert settings.capital_for(before)==settings.capital_for(after)==100
    assert AccountBudget.from_account(after).spendable_usd==80
    manager=BudgetRiskManager(RISK,settings)
    assert manager.build_order(BUY,before,None,6).qty==manager.build_order(BUY,after,None,6).qty


@pytest.mark.parametrize('cash,power',[(0,1000),(5.99,1000),(100,.50),(1,1000)])
def test_held_value_and_margin_buying_power_cannot_replace_cash(cash,power):
    assert BudgetRiskManager(RISK,PocketSettings()).build_order(BUY,AccountSnapshot(cash,100,power),None,6) is None


@pytest.mark.parametrize('account',[AccountSnapshot(math.nan,100,100),AccountSnapshot(100,math.inf,100),
    AccountSnapshot(10,100,-1),AccountSnapshot(True,100,100),AccountSnapshot(101,100,101)])
def test_invalid_account_never_gets_a_fallback_budget(account):
    with pytest.raises(ValueError,match='account_cash_budget_invalid'):
        AccountBudget.from_account(account)
    assert BudgetRiskManager(RISK,PocketSettings()).build_order(BUY,account,None,6) is None


def test_deposit_and_withdrawal_change_next_sizing_without_restart():
    manager=BudgetRiskManager(RISK,PocketSettings())
    small=manager.build_order(BUY,AccountSnapshot(60,60,60),None,6)
    deposited=manager.build_order(BUY,AccountSnapshot(200,200,200),None,6)
    withdrawn=manager.build_order(BUY,AccountSnapshot(2,2,1000),None,6)
    assert small.qty < deposited.qty and withdrawn is None


def test_reservations_reduce_cash_without_reducing_allocation_basis():
    account=CycleReservationLedger(buy_notional=94).adjusted_account(AccountSnapshot(100,100,1000))
    assert account.cash==6 and account.equity==100
    assert BudgetRiskManager(RISK,PocketSettings()).build_order(BUY,account,None,6) is None


def test_symbol_buying_power_does_not_subtract_cash_buffer_twice():
    # $100 cash, $15 symbol capacity, $10 reserve => $15 ceiling, not $5.
    from nasdaq_auto_trader.cash_first_capacity import check_buy_capacity
    market=SimpleNamespace(get_overseas_buy_capacity=lambda s,p:{'available_amount':15,'available_quantity':2})
    checked,_=check_buy_capacity(market,AccountSnapshot(100,100,100),'TEST',6,6.02)
    assert checked.cash==100 and checked.buying_power==15
    budget=AccountBudget.from_account(checked)
    assert budget.purchase_cash(.1)==15
    assert BudgetRiskManager(RISK,PocketSettings()).build_order(BUY,checked,None,6).qty==2


def test_exact_entry_fee_and_cash_reserve_stay_inside_actual_cash():
    manager=BudgetRiskManager(RISK,PocketSettings())
    for cash in (6,10,20,44.82,55.21,100):
        a=AccountSnapshot(cash,cash,min(cash,30))
        order=manager.build_order(BUY,a,None,6)
        if order:
            notional=order.qty*6
            assert notional+max(.055,notional*.003)<=min(a.cash-a.equity*.1,a.buying_power)+1e-9


def gate(tmp_path,monkeypatch,cash=100,equity=100,power=1000,capacity_qty=100,pending=None,positions=None):
    web=LiveWebService(tmp_path)
    web.service=SimpleNamespace(runtime=SimpleNamespace(config=SimpleNamespace(risk=RISK)))
    web.settings=lambda:PocketSettings()
    web.account_id='test'
    web.schedule=None
    web._original_order_check=None
    web.store.loss_block=lambda *args:''
    events=[]
    client=SimpleNamespace(
        get_account=lambda refresh: events.append(('account',refresh)) or AccountSnapshot(cash,equity,cash),
        list_positions=lambda refresh: positions or {},list_open_orders=lambda:pending or [],
        get_overseas_buy_capacity=lambda s,p: events.append(('capacity',s,p)) or {'available_amount':power,'available_quantity':capacity_qty})
    monkeypatch.setattr('nasdaq_auto_trader.production_checks.make_client',lambda *a,**k:client)
    monkeypatch.setattr('nasdaq_auto_trader.production_fees.load_fee_schedule',lambda *a:SimpleNamespace(commission_rate=.003,minimum_fee_usd=.02))
    return web,events


@pytest.mark.parametrize('cash,equity,power,qty,reason',[(100,100,1000,100,''),(2,100,1000,100,'pocket_budget_exceeded'),
    (100,100,5,100,'pocket_budget_exceeded'),(100,100,100,0,'pocket_budget_exceeded')])
def test_final_order_gate_refreshes_cash_and_symbol_capacity(tmp_path,monkeypatch,cash,equity,power,qty,reason):
    web,events=gate(tmp_path,monkeypatch,cash=cash,equity=equity,power=power,capacity_qty=qty)
    assert web._order_check(OrderRequest('TEST','buy',type='limit',qty=1,limit_price=6))==reason
    assert events==[('account',True),('capacity','TEST',6)]


def test_pending_order_blocks_without_reusing_its_cash(tmp_path,monkeypatch):
    web,events=gate(tmp_path,monkeypatch,pending=[SimpleNamespace(side='buy')])
    assert web._order_check(OrderRequest('TEST','buy',qty=1,limit_price=6))=='pocket_pending_orders'
    assert events==[('account',True)]


def test_existing_exposure_uses_same_capital_as_candidate_sizing(tmp_path,monkeypatch):
    web,_=gate(tmp_path,monkeypatch,cash=44.82,equity=55.2,positions={'AXIN':Position('AXIN',1,10.38,10.37)})
    assert web._order_check(OrderRequest('TEST','buy',qty=1,limit_price=6))==''
    assert web._order_check(OrderRequest('TEST','buy',qty=1,limit_price=7))=='pocket_budget_exceeded'


def test_cash_view_does_not_claim_pending_or_unavailable_money(tmp_path):
    view=AccountBudget.from_account(AccountSnapshot(44.82,55.2,44.82)).view(BudgetRiskManager(RISK,PocketSettings()).config,pending=True)
    assert view['cash_usd']==44.82 and view['allocation_basis_usd']==55.2
    assert view['purchase_cash_usd']==0 and not view['fixed_krw_ceiling_applied']
    assert LiveWebService(tmp_path).status()['account_budget']['purchase_cash_usd'] is None


def test_cash_view_shows_remaining_exposure_as_separate_entry_ceiling():
    b=AccountBudget.from_account(AccountSnapshot(44.82,55.2,44.82)).view(
        BudgetRiskManager(RISK,PocketSettings()).config,exposure_usd=10.38)
    assert b['purchase_cash_usd']==pytest.approx(39.30)
    assert b['remaining_total_exposure_usd']==pytest.approx(6.18)
    assert b['max_entry_including_fee_usd']==pytest.approx(6.18)


def test_cash_budget_does_not_change_emergency_or_profit_sells():
    order=BudgetRiskManager(RISK,PocketSettings()).build_order(TradeDecision('TEST','sell',99,6),
        AccountSnapshot(0,6,0),Position('TEST',1,6,5),6)
    assert order.side=='sell' and order.qty==1


def test_loss_limits_use_frozen_baselines_and_preserve_halts(tmp_path):
    store=PocketStore(tmp_path)
    store.observe('a',AccountSnapshot(100,100,100),NOW)
    assert store.loss_block('a',98.01,None,NOW+timedelta(minutes=1))==''
    assert store.loss_block('a',98,None,NOW+timedelta(minutes=2))=='pocket_loss_or_period_limit'
    assert store.loss_block('a',200,None,NOW+timedelta(minutes=3))=='pocket_loss_or_period_limit'
    with store.db() as db:
        assert db.execute('SELECT allowed_loss FROM loss_evidence WHERE account=?',('a',)).fetchone()[0]==2

def test_etf_core_single_share_preorder_and_budget_view(tmp_path, monkeypatch):
    from nasdaq_auto_trader.strategy_config import StrategyConfig
    web, _ = gate(tmp_path, monkeypatch, cash=89.18, equity=133.70, power=89.18, capacity_qty=1)
    web.service.runtime.config = SimpleNamespace(risk=RISK, strategy=StrategyConfig(etf_core_mode_enabled=True))
    # 1 share at 87.50 + 0.3% fee (0.27) = 87.77 <= 89.18 (passes even though 2% buffer would leave 86.51)
    assert web._order_check(OrderRequest('SPYM', 'buy', type='limit', qty=1, limit_price=87.50)) == ''
    # Exceeding spendable cash + fee is still blocked
    assert web._order_check(OrderRequest('SPYM', 'buy', type='limit', qty=1, limit_price=89.10)) == 'pocket_budget_exceeded'
    # Small-cap non-core symbol still obeys small-cap caps when ETF core is off
    web.service.runtime.config = SimpleNamespace(risk=RISK, strategy=StrategyConfig(etf_core_mode_enabled=False))
    assert web._order_check(OrderRequest('TEST', 'buy', type='limit', qty=1, limit_price=36.0)) == 'pocket_price_or_quantity'
    # Budget view reflects ETF core spendable cash when enabled, and small-cap 35 cap when disabled
    web.account = AccountSnapshot(89.18, 133.70, 89.18)
    web.positions = []
    web.open_orders = []
    web.error = ''
    web.last_scan = '2026-12-22T00:00:00+00:00'
    manager = BudgetRiskManager(RISK, PocketSettings())
    off_view = web._budget_view(manager)
    assert off_view['max_entry_including_fee_usd'] == 35
    assert off_view.get('etf_core_mode') is not True
    web.service.runtime.config = SimpleNamespace(risk=RISK, strategy=StrategyConfig(etf_core_mode_enabled=True))
    on_view = web._budget_view(manager)
    assert on_view['etf_core_mode'] is True
    assert on_view['max_entry_including_fee_usd'] == 89.18
    assert on_view['purchase_cash_usd'] == 89.18
    assert on_view['cash_buffer_usd'] == 0.0
