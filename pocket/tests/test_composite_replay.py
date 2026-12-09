from __future__ import annotations
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from nasdaq_auto_trader.backtest import Backtester
from nasdaq_auto_trader.models import Bar,TradeDecision,OrderRequest,AccountSnapshot
from nasdaq_auto_trader.pocket_replay import RankedEntrySelector
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.risk import RiskConfig


class AlwaysTrade:
    def decide(self,symbol,bars,position):
        return TradeDecision(symbol,'sell' if position else 'buy',5,bars[-1].close,[],.2)


class OneShare:
    def build_order(self,decision,account,position,price):
        return OrderRequest(decision.symbol,decision.action,qty=1)


def data():
    return {s:[Bar(s,f'2026-01-{day:02}',10,11,9,10,1_000_000) for day in range(1,5)]
            for s in ('AAA','ZZZ')}


class CompositeReplayTests(unittest.TestCase):
    def test_rank_order_one_buy_and_exits_independent_of_shortlist(self):
        selections=iter([('ZZZ','AAA'),(),(),()])
        result=Backtester(AlwaysTrade(),OneShare(),entry_selector=lambda *args:next(selections),
                          max_buys_per_cycle=1).run(data(),100)
        self.assertEqual([(t.symbol,t.side) for t in result.trades],[('ZZZ','buy'),('ZZZ','sell')])

    def test_history_callback_never_sees_future_bars(self):
        seen=[]
        def selector(histories,positions,account,stamp):
            self.assertTrue(all(b.timestamp<=stamp for bars in histories.values() for b in bars))
            self.assertTrue(all(isinstance(bars,tuple) for bars in histories.values()))
            seen.append(stamp)
            return ()
        result=Backtester(AlwaysTrade(),OneShare(),entry_selector=selector).run(data(),100)
        self.assertEqual(len(seen),4);self.assertEqual(len(result.trades),0)

    def test_selector_cannot_return_unavailable_or_duplicate_symbol(self):
        for symbols in [('OUTSIDE',),('AAA','AAA')]:
            with self.assertRaisesRegex(ValueError,'unavailable'):
                Backtester(AlwaysTrade(),OneShare(),entry_selector=lambda *a:symbols).run(data(),100)

    def test_default_backtester_preserves_multiple_entries(self):
        result=Backtester(AlwaysTrade(),OneShare()).run(data(),100)
        self.assertEqual({t.symbol for t in result.trades if t.side=='buy'},{'AAA','ZZZ'})

    def test_real_selector_filters_members_and_risk_then_calls_production_ranker(self):
        settings=PocketSettings()
        risk=RiskConfig(max_position_pct=.30,max_total_exposure_pct=.30,min_order_notional=0,
                        integer_quantity_enabled=True,max_order_notional=35)
        snapshot=SimpleNamespace(symbols=(SimpleNamespace(symbol='AAA'),))
        selector=RankedEntrySelector(snapshot,object(),AlwaysTrade(),risk,settings)
        histories={s:tuple(bars) for s,bars in data().items()}
        with patch('nasdaq_auto_trader.pocket_replay.select_symbols',return_value=SimpleNamespace(
            status='selected',selected_symbols=('AAA',))) as rank:
            self.assertEqual(selector(histories,{},AccountSnapshot(60,60,60),'2026-01-04'),('AAA',))
            self.assertEqual(rank.call_args.kwargs['eligible_symbols'],frozenset({'AAA'}))
            self.assertEqual(set(rank.call_args.args[2]),{'AAA'})
            self.assertEqual(rank.call_args.kwargs['selection_limit'],3)

    def test_ranking_not_run_when_budget_cannot_buy_one_share(self):
        snapshot=SimpleNamespace(symbols=(SimpleNamespace(symbol='AAA'),))
        selector=RankedEntrySelector(snapshot,object(),AlwaysTrade(),RiskConfig(),PocketSettings())
        with patch('nasdaq_auto_trader.pocket_replay.select_symbols') as rank:
            self.assertEqual(selector({s:tuple(b) for s,b in data().items()},{},AccountSnapshot(2,2,2),'2026-01-04'),())
            rank.assert_not_called()

    def test_bad_cycle_limit_is_rejected(self):
        for value in (0,-1,True,1.5):
            with self.assertRaises(ValueError):Backtester(AlwaysTrade(),OneShare(),max_buys_per_cycle=value)

    def test_research_runs_actual_ranking_and_remains_ineligible_for_live(self):
        import math
        from datetime import date,timedelta
        from nasdaq_auto_trader.config import AppConfig
        from nasdaq_auto_trader.pocket_research import evaluate
        from nasdaq_auto_trader.quant_data.symbol_selector import ResolvedStrategy
        from nasdaq_auto_trader.ai_quant_lab.registry_models import StrategyStatus
        from tests.ai_quant_fixtures import valid_spec
        from tests.config_engine_fixtures import compact_strategy_config
        spec=valid_spec();spec=replace(spec,entry_rule=replace(spec.entry_rule,threshold=0))
        resolution=ResolvedStrategy(spec,'isolated-real-ranker',StrategyStatus.CHAMPION)
        snapshot=SimpleNamespace(symbols=(SimpleNamespace(symbol='T'),),universe_id='nasdaq_100',
            effective_date=date(2026,10,16),checksum='isolated-membership')
        bars=[]
        for i in range(400):
            price=6+math.sin(i/6)*.5+i*.001
            bars.append(Bar('T',(date(2024,1,1)+timedelta(days=i)).isoformat(),price,price+.05,price-.05,price,100000))
        risk=RiskConfig(max_position_pct=.30,max_total_exposure_pct=.30,min_order_notional=0,
            integer_quantity_enabled=True,max_order_notional=35)
        result=evaluate({'T':bars},AppConfig(risk=risk,strategy=compact_strategy_config()),PocketSettings(),
            SimpleNamespace(commission_rate=.003,tax_rate=.0001,minimum_fee_usd=.02),
            snapshot=snapshot,resolution=resolution)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['protocol'],'composite-ranking-efficiency-holdout-v4')
        self.assertEqual(result['ranking_contract']['strategy_digest'],'isolated-real-ranker')
        self.assertGreater(result['holdout']['ranking_cycles'],0)
        self.assertGreater(result['holdout']['selected_cycles'],0)
        self.assertFalse(result['eligible_for_live'])
        self.assertIn('intraday_quote_and_execution_replay',result['pending_requirements'])


if __name__=='__main__':unittest.main()
