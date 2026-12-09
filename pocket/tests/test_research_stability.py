from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader import pocket_research as research
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.models import Bar
from nasdaq_auto_trader.pocket_policy import PocketSettings
from tests.config_engine_fixtures import compact_strategy_config


def metrics(returns, drawdowns, closed=(2, 2, 2)):
    return [{'return_pct': value, 'drawdown_pct': drawdown, 'closed_trades': trades}
            for value, drawdown, trades in zip(returns, drawdowns, closed, strict=True)]


@pytest.mark.parametrize(('returns','drawdowns','closed','reason'), [
    ((25, .9, .9), (1, 1, 1), (2, 2, 2), 'development_improvement_inconsistent'),
    ((3, 3, 3), (1, 1, 1), (3, 0, 0), 'development_trade_sample_insufficient'),
    ((5, 5, 5), (1, 3, 3), (2, 2, 2), 'development_drawdown_exceeds_limit'),
])
def test_large_returns_cannot_hide_unstable_sparse_or_riskier_development(returns,drawdowns,closed,reason):
    base=metrics((1,1,1),(1,1,1))
    result=research._compare_development(metrics(returns,drawdowns,closed),base)
    assert not result['passed']
    assert reason in result['reasons']


def bars(holdout_price=6):
    start=date(2024,1,1)
    result=[]
    for i in range(400):
        # Change only the scored holdout, leaving development and warmup intact.
        value=holdout_price if i>=400-research.TEST_BARS else 6
        result.append(Bar('T',(start+timedelta(days=i)).isoformat(),value,value+.1,value-.1,value,100000))
    return result


def eval_data(data):
    config=AppConfig(strategy=compact_strategy_config(sma_fast=5,sma_slow=20,buy_score=5))
    fees=SimpleNamespace(commission_rate=.003,tax_rate=.0001,minimum_fee_usd=.02)
    return research.evaluate({'T':data},config,PocketSettings(),fees,capital_usd=137.4)


def test_development_windows_use_only_prior_warmup_and_do_not_overlap_holdout(monkeypatch):
    source=bars(); calls=[]
    class Book:
        def __init__(self, strategy, risk, **kwargs): self.strategy=strategy
        def run(self, data, capital):
            observed=data['T']
            # Even when a window begins amid a strong trend, warmup cannot
            # create a position or pass a decision to the evaluation period.
            assert self.strategy.decide('T',observed[:research.WARMUP],None).action=='hold'
            calls.append((observed[0].timestamp,observed[research.WARMUP].timestamp,observed[-1].timestamp,capital))
            return SimpleNamespace(return_pct=0,max_drawdown_pct=0,starting_cash=capital,
                                   ending_value=capital,trades=(),rejections=())
    monkeypatch.setattr(research,'Backtester',Book)
    result=eval_data(source)
    assert result['research_recommendation']=='retain_incumbent'
    assert not result['development_challenger_selected'] and not result['eligible_for_live']
    assert result['parameters']['buy_score']==5
    stricter = [row['parameters'] for row in result['development_candidates']
                if row['parameters']['buy_score'] > 5]
    assert stricter == [result['parameters'] | {'buy_score': 6}]
    assert result['baseline_holdout']['net_pnl_per_traded_dollar_pct'] is None
    windows=result['development_windows']
    assert len(windows)==3
    assert all(a['scored_end']<b['scored_start'] for a,b in zip(windows,windows[1:]))
    dates=[bar.timestamp for bar in source]
    for row in windows:
        assert dates.index(row['scored_start'])-dates.index(row['warmup_start'])==64
        assert row['scored_end']<=result['development_end']
    assert len(calls)==result['search_candidates']*3+1  # incumbent final test runs once
    assert all(call[-1]==137.4 for call in calls)  # independent cash reset, no path carryover
    holdout=calls[-1]
    assert dates.index(holdout[0])-dates.index(result['development_end'])-1==research.EMBARGO
    assert holdout[1:3]==(result['test_start'],result['test_end'])


def test_select_once_on_development_and_never_choose_another_challenger_from_holdout(monkeypatch):
    observed_holdout=[]
    class Book:
        def __init__(self,strategy,risk,**kwargs): self.config=strategy.strategy.config
        def run(self,data,capital):
            observed=data['T']; first=observed[research.WARMUP]
            identity=(self.config.sma_fast,self.config.sma_slow,self.config.buy_score)
            if len(observed)==research.WARMUP+research.TEST_BARS:
                observed_holdout.append(identity)
                # A runner-up looks excellent on holdout but must never be tested.
                value={(5,20,5):2,(5,20,4):(-3 if first.close==6 else 6),(10,30,4):25}.get(identity,0)
            else:
                value={(5,20,5):1,(5,20,4):4,(10,30,4):3}.get(identity,0)
            return SimpleNamespace(return_pct=value,max_drawdown_pct=1,starting_cash=capital,
                ending_value=capital*(1+value/100),trades=(SimpleNamespace(side='sell',notional=10,fee=.04),)*3,rejections=())
    monkeypatch.setattr(research,'Backtester',Book)
    bad=eval_data(bars(6));good=eval_data(bars(7))
    assert bad['parameters']==good['parameters']
    assert bad['development_candidates']==good['development_candidates']
    assert bad['parameters']['buy_score']==4
    assert bad['development_challenger_selected']
    assert observed_holdout==[(5,20,5),(5,20,4)]*2
    assert bad['research_recommendation']=='retain_incumbent'
    assert not bad['historical_screen_passed']
    assert good['historical_screen_passed']
    assert good['research_recommendation']=='forward_shadow_review_only'
    assert not bad['eligible_for_live'] and not good['eligible_for_live']
    assert good['holdout']['simulated_fees_usd'] == pytest.approx(.12)
    assert good['holdout']['traded_notional_usd'] == 30
    assert good['holdout']['net_pnl_per_traded_dollar_pct'] == pytest.approx(100 * (137.4 * .06) / 30)


def test_larger_return_from_disproportionate_turnover_fails_development_or_holdout(monkeypatch):
    class Book:
        def __init__(self, strategy, risk, **kwargs):
            self.config = strategy.strategy.config

        def run(self, data, capital):
            holdout = len(data['T']) == research.WARMUP + research.TEST_BARS
            score = self.config.buy_score
            value = {4: 4, 5: 1, 6: 2}[score]
            notional = 100 if score == 4 or (holdout and score == 6) else 10
            trades = (SimpleNamespace(side='buy', notional=notional, fee=.02),
                      SimpleNamespace(side='sell', notional=notional, fee=.03)) * 3
            return SimpleNamespace(starting_cash=capital, ending_value=capital*(1+value/100),
                                   return_pct=value, max_drawdown_pct=1, trades=trades, rejections=())

    monkeypatch.setattr(research, 'Backtester', Book)
    result = eval_data(bars())
    loose = next(row for row in result['development_candidates'] if row['parameters']['buy_score'] == 4)
    assert loose['comparison']['reasons'] == ['development_execution_efficiency_not_improved']
    assert result['parameters']['buy_score'] == 6
    assert result['improvement_percentage_points'] > 0
    assert result['holdout_reasons'] == ['holdout_execution_efficiency_not_improved']
    assert result['historical_screen_passed'] is False
    assert result['holdout']['traded_notional_usd'] == 600
    assert result['holdout']['simulated_fees_usd'] == pytest.approx(.15)
    assert result['development']['net_pnl_usd'] == pytest.approx(3*137.4*.02)
    assert result['development']['traded_notional_usd'] == 180
