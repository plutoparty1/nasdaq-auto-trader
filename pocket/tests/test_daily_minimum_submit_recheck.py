"""Retired daily-minimum flags cannot manufacture an exception to ordinary entry."""
from dataclasses import replace
from pathlib import Path
import pytest
from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.models import AccountSnapshot,TradeDecision
from nasdaq_auto_trader.daily_buy_objective import daily_minimum_decision
from nasdaq_auto_trader.strategy import TechnicalStrategy
from tests.auto_symbol_live_guard_fixtures import _LiveBroker,_live_engine,_write_champion
from tests.test_auto_symbol_engine import _guard
from tests.test_automatic_entry_eligibility import price_bars

class AffordableMarket:
    def get_stock_bars(self,symbols,*args,**kwargs):
        return {'WBD':price_bars('WBD',[1+i*.005 for i in range(220)])} if 'WBD' in symbols else {}
    def get_latest_quotes(self,symbols):return {s:{'bp':2.095,'ap':2.1} for s in symbols}
    def get_account(self,refresh=False):return AccountSnapshot(63.09,63.09,63.09)
    def list_positions(self,refresh=False):return {}
    def get_overseas_buying_power(self,*args):return 63.09

@pytest.mark.parametrize('mode',['live','paper','dry_run'])
@pytest.mark.parametrize('legacy',[False,True])
def test_daily_minimum_flag_does_not_submit_when_ranked_entry_fails(tmp_path:Path,mode,legacy):
    from tests.test_auto_symbol_engine import _write_paper_strategy
    paths=StrategyArtifactPaths.from_root(tmp_path/'artifacts')
    _write_champion(paths,threshold=.99);_write_paper_strategy(paths,threshold=.99)
    broker=_LiveBroker('accepted')
    engine=_live_engine(paths,_guard(paths,tmp_path),broker,issue_authorization=False,
                        daily_forced=True,market_data=AffordableMarket())
    engine.config=replace(engine.config,mode=mode)
    engine.trading_settings=replace(engine.trading_settings,daily_minimum_buy_enabled=legacy)
    results=engine.run_once()
    assert not broker.orders and not results
    assert engine.last_selection_report.status=='no_trade'

@pytest.mark.parametrize('due',[False,True])
def test_retired_helper_preserves_no_trade_and_risk_distance(due):
    bars=price_bars('WBD',[1+i*.005 for i in range(220)])
    decision=TradeDecision('WBD','hold',0,bars[-1].close,['below_long_regime'],1.0)
    actual=daily_minimum_decision(TechnicalStrategy(),decision,bars,None,due=due)
    assert actual==decision
