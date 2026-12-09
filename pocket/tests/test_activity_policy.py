from dataclasses import replace
from datetime import UTC,datetime
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile
from nasdaq_auto_trader.pocket_policy import PocketSettings,BudgetRiskManager
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.risk import RiskConfig
from nasdaq_auto_trader.production_sizing import candidate_runtime
from nasdaq_auto_trader.production_runtime import ProductionRuntime
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.automatic_selection import _shortlist_symbols


class ActivityPolicyTests(unittest.TestCase):
    def test_frequent_increases_opportunities_without_increasing_risk_capital(self):
        normal=PocketSettings();frequent=replace(normal,activity_mode='frequent')
        self.assertEqual((normal.scan_interval_minutes,normal.daily_attempt_limit,normal.shortlist_limit),(5,2,30))
        self.assertEqual((frequent.scan_interval_minutes,frequent.daily_attempt_limit,frequent.shortlist_limit),(1,6,60))
        self.assertEqual(normal.capital_usd,frequent.capital_usd)
        self.assertEqual(BudgetRiskManager(RiskConfig(),normal).config,
                         BudgetRiskManager(RiskConfig(),frequent).config)
        self.assertNotEqual(normal.trading_terms(),frequent.trading_terms())
    def test_attempts_remain_durable_and_unknown_attempts_consume_the_ceiling(self):
        with tempfile.TemporaryDirectory() as temp:
            store=PocketStore(Path(temp));now=datetime.now(UTC)
            for n in range(6):self.assertTrue(store.claim_buy('a','2026-10-19','T',now,intent=str(n),max_attempts=6))
            restarted=PocketStore(Path(temp))
            self.assertFalse(restarted.claim_buy('a','2026-10-19','T',now,intent='later',max_attempts=6))
            self.assertTrue(restarted.claim_buy('b','2026-10-19','T',now,max_attempts=6))
            for bad in (0,7,True,2.5):
                with self.assertRaises(ValueError):store.claim_buy('a','x','T',now,max_attempts=bad)
    def test_runtime_cadence_uses_the_reviewed_activity_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);policy=PocketSettings(activity_mode='frequent')
            (root/'pocket-policy.json').write_text(json.dumps(policy.trading_terms()))
            runtime=ProductionRuntime(root,root,root/'python',AppConfig(),TradingSettings(),
                                      StrategyArtifactPaths.from_root(root/'ai'))
            result=candidate_runtime(runtime)
            self.assertEqual(result.settings.unattended_interval_minutes,1)
    def test_live_shortlist_request_receives_sixty_only_when_selected(self):
        class Market:
            def get_liquid_overseas_symbols(self,members,limit):self.limit=limit;return ['T']
        market=Market()
        # Protocol is runtime-checkable and requires just this market method.
        config=replace(AppConfig(),broker='kis')
        _shortlist_symbols(config,market,(SimpleNamespace(symbol='T'),),60)
        self.assertEqual(market.limit,60)

    def test_sixty_candidate_policy_passes_the_actual_kis_adapter(self):
        from nasdaq_auto_trader.brokers.kis_client import KISClient,KISCredentials
        from nasdaq_auto_trader.brokers.common import BrokerRequestError
        from nasdaq_auto_trader.pocket_market import CachedMarket
        from unittest.mock import Mock
        client=KISClient(KISCredentials('test','test','00000000',paper=False))
        symbols=[f'T{i}' for i in range(65)]
        client._request=Mock(return_value={'output2':[{'symb':s,'last':'6'} for s in symbols]})
        market=CachedMarket(client,PocketSettings(activity_mode='frequent'),18)
        config=replace(AppConfig(),broker='kis')
        result=_shortlist_symbols(config,market,tuple(SimpleNamespace(symbol=s) for s in symbols),60)
        self.assertEqual(result,symbols[:60])
        client._request.assert_called_once()
        client._request.reset_mock()
        for bad in (61,True,1.5,0):
            with self.assertRaises(BrokerRequestError):client.get_liquid_overseas_symbols(set(symbols),bad)
        client._request.assert_not_called()
    def test_unknown_activity_mode_rejected(self):
        for value in ('infinite',True,None):
            with self.assertRaises(ValueError):PocketSettings.parse({'activity_mode':value})

    def test_confirmed_fee_profile_cannot_lower_a_more_conservative_cost_floor(self):
        from nasdaq_auto_trader.production_sizing import candidate_configuration
        risk=RiskConfig(estimated_roundtrip_cost_pct=.01,
            estimated_roundtrip_minimum_cost_usd=.11,estimated_sell_tax_pct=.001)
        result,_=candidate_configuration(AppConfig(risk=risk),TradingSettings(),
            SimpleNamespace(commission_rate=.003,minimum_fee_usd=.02,tax_rate=.0001,source='test'))
        self.assertEqual(result.risk.estimated_roundtrip_minimum_cost_usd,.11)
        self.assertEqual(result.risk.estimated_roundtrip_cost_pct,.01)
        self.assertEqual(result.risk.estimated_sell_tax_pct,.001)


if __name__=='__main__':unittest.main()
