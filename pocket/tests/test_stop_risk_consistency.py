from dataclasses import replace
from datetime import UTC,datetime,timedelta
from unittest.mock import patch

import pytest

from nasdaq_auto_trader.automatic_entry_eligibility import EntryEligibilityContext
from nasdaq_auto_trader.automatic_risk import AutomaticRiskLimits
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.entry_pricing import price_entry_decision
from nasdaq_auto_trader.legacy_research_strategy import LegacyResearchStrategy
from nasdaq_auto_trader.models import AccountSnapshot,Bar,Position,TradeDecision
from nasdaq_auto_trader.pocket_policy import BudgetRiskManager,PocketSettings,cents
from nasdaq_auto_trader.risk import RiskConfig
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig
from nasdaq_auto_trader.strategy_stop_risk import planned_stop_distance


def bars(price=10,spread=.01):
    return [Bar('T',(datetime(2026,1,1)+timedelta(days=i)).date().isoformat(),
                price,price+spread,price-spread,price,1000000) for i in range(70)]


@pytest.mark.parametrize('volatility,first_exit,reason',[(.30,.30,'fixed_stop_loss'),(.02,.06,'atr_stop_loss')])
def test_stable_sizing_covers_both_possible_first_protective_exits(volatility,first_exit,reason):
    config=StrategyConfig(stop_loss_pct=.03,trailing_stop_enabled=False)
    strategy=TechnicalStrategy(config)
    distance=strategy._risk_per_share(bars(),10)
    assert distance==pytest.approx(.30)
    assert distance>=first_exit
    with patch('nasdaq_auto_trader.strategy.atr',return_value=volatility):
        sold=strategy.protective_exit('T',bars(),Position('T',1,10-first_exit-1e-9,10))
    assert sold is not None and sold.reasons==[reason]


@pytest.mark.parametrize('spread',[.01,.30])
def test_ask_repricing_uses_the_same_fixed_stop_geometry(spread):
    config=StrategyConfig(stop_loss_pct=.03)
    decision=TradeDecision('T','buy',8,10,[],.30)
    repriced=price_entry_decision(decision,12,.03,bars=bars(spread=spread),strategy_config=config)
    assert repriced.latest_price==12
    assert repriced.risk_per_share==pytest.approx(.36)


@pytest.mark.parametrize('value',[0,-1,float('nan'),float('inf')])
def test_invalid_atr_never_creates_zero_risk_or_an_at_entry_exit(value):
    strategy=TechnicalStrategy(StrategyConfig(stop_loss_pct=.03,trailing_stop_enabled=False))
    assert strategy._risk_per_share(bars(),10)==pytest.approx(.30)
    with patch('nasdaq_auto_trader.strategy.atr',return_value=value):
        assert strategy.protective_exit('T',bars(),Position('T',1,10,10)) is None


@pytest.mark.parametrize('value',[0,-1,float('nan'),float('inf')])
def test_invalid_atr_multipliers_do_not_create_immediate_protective_orders(value):
    config=StrategyConfig(stop_loss_pct=.03,atr_stop_multiplier=value,atr_take_profit_multiplier=value)
    strategy=TechnicalStrategy(config)
    assert strategy._risk_per_share(bars(),10)==pytest.approx(.30)
    assert strategy.protective_exit('T',bars(),Position('T',1,10,10)) is None


@pytest.mark.parametrize('price',[0,-1,float('nan'),float('inf')])
def test_invalid_entry_prices_fail_closed(price):
    assert planned_stop_distance(StrategyConfig(),bars(),price) is None
    decision=TradeDecision('T','buy',8,10,[],.3)
    assert price_entry_decision(decision,price,.03,bars=bars(),strategy_config=StrategyConfig()).action=='hold'


def test_matching_a_fixed_stop_can_buy_one_share_without_widening_any_limit():
    policy=PocketSettings()
    risk=RiskConfig(max_position_pct=.3,max_total_exposure_pct=.3,min_order_notional=0,
        integer_quantity_enabled=True,allow_additional_buy=False,risk_per_trade_pct=.01,
        estimated_roundtrip_cost_pct=.008,estimated_roundtrip_minimum_cost_usd=.11,estimated_sell_tax_pct=.0001)
    account=AccountSnapshot(policy.capital_usd,policy.capital_usd,policy.capital_usd)
    manager=BudgetRiskManager(risk,policy);history=bars(7.61,.14)
    old=LegacyResearchStrategy(StrategyConfig(stop_loss_pct=.03))._risk_per_share(history,7.62)
    new=TechnicalStrategy(StrategyConfig(stop_loss_pct=.03))._risk_per_share(history,7.62)
    assert manager.build_order(TradeDecision('T','buy',8,7.62,[],old),account,None,7.62) is None
    order=manager.build_order(TradeDecision('T','buy',8,7.62,[],new),account,None,7.62)
    assert order is not None and order.qty==1
    fee=cents(max(order.qty*7.62*.003,.11/2),up=True)
    tax=cents(order.qty*7.62*.0001,up=True)
    loss=order.qty*new+2*fee+tax+order.qty*7.62*.002
    assert loss<=policy.capital_usd*.01
    assert order.qty*7.62+fee<=policy.capital_usd*.30


def test_selection_and_final_order_sizing_share_the_same_quote_stop_calculation():
    policy=PocketSettings();price=7.62
    risk=RiskConfig(max_position_pct=.3,max_total_exposure_pct=.3,min_order_notional=0,
        integer_quantity_enabled=True,risk_per_trade_pct=.01,
        estimated_roundtrip_cost_pct=.008,estimated_roundtrip_minimum_cost_usd=.11,estimated_sell_tax_pct=.0001)
    strategy=StrategyConfig(stop_loss_pct=.03,long_sma=20)
    config=AppConfig(strategy=strategy,risk=risk)
    account=AccountSnapshot(policy.capital_usd,policy.capital_usd,policy.capital_usd)
    history=bars(7.61,.14)
    context=EntryEligibilityContext(account,{},entry_prices={'T':price},
        risk_factory=lambda r:BudgetRiskManager(r,policy))
    limits=AutomaticRiskLimits(.3,.3,35,0,.01)
    with patch.object(TechnicalStrategy,'_buy_score',return_value=(8,['observed_test_signal'])),patch.object(TechnicalStrategy,'_sell_score',return_value=(0,[])):
        result=context.evaluate(config,{'T':history},limits,datetime(2026,10,19,15,tzinfo=UTC))
        decision=TechnicalStrategy(strategy).decide('T',history,None)
    decision=price_entry_decision(decision,price,.03,bars=history,strategy_config=strategy)
    order=BudgetRiskManager(risk,policy).build_order(decision,account,None,price)
    assert result.eligible_symbols==frozenset({'T'})
    assert order is not None and order.qty==1


def test_offline_legacy_comparator_retains_old_risk_distance():
    config=StrategyConfig(stop_loss_pct=.03)
    assert LegacyResearchStrategy(config)._risk_per_share(bars(10,.3),10)>.3
    assert TechnicalStrategy(config)._risk_per_share(bars(10,.3),10)==pytest.approx(.3)


def test_diagnostic_stop_thresholds_match_invalid_atr_and_multiplier_guards():
    from nasdaq_auto_trader.exit_diagnostics import exit_diagnostics
    history=bars(10,0)
    context=exit_diagnostics(TechnicalStrategy(),history,Position('T',1,10,10))
    assert context.atr_stop_price is None
    assert context.atr_status=='invalid_nonpositive'
    assert context.effective_stop_price==pytest.approx(9.3)
    invalid_multiplier=TechnicalStrategy(StrategyConfig(atr_stop_multiplier=0,atr_take_profit_multiplier=0))
    context=exit_diagnostics(invalid_multiplier,bars(),Position('T',1,10,10))
    assert context.atr_stop_price is None and context.atr_take_profit_price is None


def test_tight_entry_atr_cannot_expand_quantity_when_the_atr_stop_later_widens():
    policy=PocketSettings()
    risk=RiskConfig(max_position_pct=.3,max_total_exposure_pct=.3,min_order_notional=0,
        integer_quantity_enabled=True,risk_per_trade_pct=.01,
        estimated_roundtrip_cost_pct=.008,estimated_roundtrip_minimum_cost_usd=.11,estimated_sell_tax_pct=.0001)
    config=StrategyConfig(stop_loss_pct=.03)
    strategy=TechnicalStrategy(config)
    early=strategy._risk_per_share(bars(6,.005),6)
    later=strategy._risk_per_share(bars(6,.1),6)
    assert early==pytest.approx(.18) and later==pytest.approx(early)
    account=AccountSnapshot(policy.capital_usd,policy.capital_usd,policy.capital_usd)
    order=BudgetRiskManager(risk,policy).build_order(TradeDecision('T','buy',8,6,[],early),account,None,6)
    assert order is not None and order.qty==2
    fee=cents(max(order.qty*6*.003,.055),up=True)
    planned=order.qty*later+2*fee+cents(order.qty*6*.0001,up=True)+order.qty*6*.002
    assert planned<=policy.capital_usd*.01
