"""Production lifecycle exercised with isolated credentials and read-only fakes."""
from __future__ import annotations
import json
import os
from pathlib import Path
import tempfile
import unittest
from dataclasses import asdict,replace
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace
from unittest.mock import patch

from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.ai_quant_lab.config import AIQuantConfig
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.live_authorization import broker_authorization_digest
from nasdaq_auto_trader.models import AccountSnapshot,OrderRequest
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.production_checks import preflight
from nasdaq_auto_trader.production_runtime import load_runtime
from nasdaq_auto_trader.risk import RiskConfig
from tests.auto_symbol_live_guard_fixtures import _write_champion


class ReleaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='nasdaq-lifecycle-')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.app=self.root/'app';self.app.mkdir()
        self.broker=self.root/'broker';self.broker.mkdir()
        self.env=patch.dict(os.environ,{'LOCALAPPDATA':str(self.root/'local'),'APPDATA':str(self.root/'roaming')})
        self.env.start();self.addCleanup(self.env.stop)
        # Never inherit a user's external live universe in an isolated test.
        self.old_universe=os.environ.pop('NASDAQ_UNIVERSE_FILE',None)
        self.addCleanup(self.restore_universe)
        source=self.root/'credentials.json'
        source.write_text(json.dumps({'broker':'kis','kis':{'app_key':'isolated-sandbox-key',
            'app_secret':'isolated-sandbox-secret','account_no':'00000000','paper':False}}),encoding='utf-8')
        (self.app/'credential-source.txt').write_text(str(source),encoding='utf-8')
        config=AppConfig(risk=RiskConfig(max_position_pct=.30,max_total_exposure_pct=.30,
            risk_per_trade_pct=.01,min_order_notional=0,max_order_notional=35),
            strategy=replace(AppConfig().strategy,stop_loss_pct=.03))
        (self.app/'config.operating.json').write_text(json.dumps(asdict(config)),encoding='utf-8')
        (self.app/'trading_config.json').write_text(json.dumps(asdict(TradingSettings(
            integer_quantity_enabled=True,unattended_interval_minutes=5))),encoding='utf-8')
        runtime=load_runtime(self.app,self.broker)
        _write_champion(runtime.paths)
        spec=runtime.paths.spec_dir/'auto-v1.json'
        payload=json.loads(spec.read_text(encoding='utf-8'))
        payload['position_sizing']['max_single_position_pct']=.30
        payload['position_sizing']['risk_per_trade_pct']=.01
        spec.write_text(json.dumps(payload),encoding='utf-8')
        ai=AIQuantConfig(max_single_position_pct=.30,max_total_exposure_pct=.30,max_order_notional=35)
        runtime.paths.ai_config_path.write_text(json.dumps(ai.to_json_object()),encoding='utf-8')
        now=datetime.now(UTC)
        (self.app/'fee-review.json').write_text(json.dumps({'commission_rate':.003,'minimum_fee_usd':.02,
            'tax_rate':.0001,'source':'isolated test fee profile','reviewed_at':(now-timedelta(minutes=1)).isoformat(),
            'account_digest':broker_authorization_digest(runtime.config),'source_kind':'manual_account_document',
            'verification_method':'manual_user_verified','confirmed':True,'currency':'USD',
            'effective_from':(now-timedelta(days=1)).date().isoformat(),'effective_to':(now+timedelta(days=30)).date().isoformat()}),encoding='utf-8')
        self.client=SimpleNamespace(get_account=lambda **kw:AccountSnapshot(62.8,62.8,62.8),
            list_positions=lambda **kw:{},list_open_orders=lambda:(),list_order_history=lambda *a:(),
            get_overseas_buy_capacity=lambda symbol,price:{'available_amount':62.8,'available_quantity':10})
        self.reads=patch('nasdaq_auto_trader.production_checks.make_client',return_value=self.client)
        self.reads.start();self.addCleanup(self.reads.stop)
        self.conflicts=patch('nasdaq_auto_trader.production_checks.conflicting_processes',return_value=[])
        self.conflicts.start();self.addCleanup(self.conflicts.stop)
        self.web=LiveWebService(self.root/'web',self.app,self.broker)
        self.addCleanup(self.web.service.shutdown)
        self.web.refresh()

    def restore_universe(self):
        if self.old_universe is None:os.environ.pop('NASDAQ_UNIVERSE_FILE',None)
        else:os.environ['NASDAQ_UNIVERSE_FILE']=self.old_universe

    def test_opening_real_service_does_not_create_trading_authority(self):
        state=self.web.status()
        self.assertTrue(state['connected']);self.assertFalse(state['on'])
        self.assertEqual(state['cash_usd'],62.8)
        self.assertFalse(self.web.schedule.path.exists())
        self.assertFalse(self.web.service.runtime.receipt_path.exists())

    def test_cashflow_import_requires_operation_off_and_keeps_account_scope(self):
        now=datetime.now(UTC)-timedelta(minutes=1)
        payload={'csv':'reference,occurred_at,currency,amount_usd,kind\nfunding-1,'+now.isoformat()+',USD,10,deposit\n',
                 'source_label':'Reviewed broker statement','reviewed':True,'account':'untrusted-account'}
        self.web.import_cashflows(payload)
        self.assertEqual(self.web.store.cashflow_performance(self.web.account_id,62.8,datetime.now(UTC))['records'],1)
        self.assertEqual(self.web.store.cashflow_performance('untrusted-account',62.8,datetime.now(UTC)),None)
        state=self.web.prepare_on();self.web.turn_on(state['review_digest'],True)
        with self.assertRaises(ValueError):self.web.import_cashflows(payload)

    def test_review_arm_restart_and_goal_preserve_exact_binding(self):
        state=self.web.prepare_on()
        self.assertTrue(state['can_confirm'],state.get('blocker_codes'))
        before=self.web.service._current_binding()
        state=self.web.turn_on(state['review_digest'],True)
        self.assertTrue(state['automatic']['enabled'])
        self.assertFalse(state['on'])  # Arm is not an order submission.
        consent=self.web.schedule.read()
        self.assertTrue(self.web.store.active_period(self.web.account_id,datetime.now(UTC)))
        self.web.configure({'goal_krw':2300})
        self.assertEqual(self.web.service._current_binding(),before)
        restarted=LiveWebService(self.root/'different-ui-folder',self.app,self.broker)
        try:
            self.assertEqual(restarted.settings().goal_krw,2300)
            self.assertEqual(restarted.schedule.read()['consent_id'],consent['consent_id'])
            self.assertEqual(restarted.store.period_id,consent['consent_id'])
            self.assertEqual(restarted.service._current_binding(),before)
        finally:restarted.service.shutdown()

    def test_research_outputs_do_not_change_operating_binding(self):
        before=self.web.service._current_binding()
        self.web.research.save(status='completed',test_result={'return_pct':1})
        self.web.research.report('2026-10-16')
        self.assertTrue((self.web.research.root/'latest-daily.html').exists())
        self.assertEqual(self.web.service._current_binding(),before)
        policy=self.app/'pocket-policy.json';payload=json.loads(policy.read_text())
        payload['budget_krw']=90000;policy.write_text(json.dumps(payload),encoding='utf-8')
        self.assertNotEqual(self.web.service._current_binding(),before)

    def test_preflight_digest_ignores_equity_but_checks_actual_funds(self):
        runtime=self.web.service.runtime
        now=datetime(2026,10,19,15,tzinfo=UTC)
        first=preflight(runtime,now)
        self.client.get_account=lambda **kw:AccountSnapshot(62.7,62.7,62.7)
        second=preflight(runtime,now)
        self.assertEqual(first['review_digest'],second['review_digest'])
        self.client.get_account=lambda **kw:AccountSnapshot(0,0,0)
        failed=preflight(runtime,now)
        self.assertIn('account_funding_required',failed['blockers'])
        self.assertNotEqual(first['review_digest'],failed['review_digest'])

    def test_stricter_raw_cap_blocks_impossible_minimum_share(self):
        path=self.app/'config.operating.json'
        value=json.loads(path.read_text());value['risk']['max_position_pct']=.05
        path.write_text(json.dumps(value),encoding='utf-8')
        state=self.web.prepare_on()
        self.assertIn('budget_cannot_afford_minimum_share',state['blocker_codes'])
        self.assertFalse(state['can_confirm'])

    def test_strictest_learned_limit_is_displayed_and_enforced(self):
        path=self.web.service.runtime.paths.ai_config_path
        value=json.loads(path.read_text());value['max_single_position_pct']=.05
        path.write_text(json.dumps(value),encoding='utf-8')
        state=self.web.prepare_on()
        self.assertEqual(state['limits']['position_pct'],5)
        self.assertIn('budget_cannot_afford_minimum_share',state['blocker_codes'])

    def test_final_order_gate_refreshes_cash_pending_and_budget(self):
        order=OrderRequest('T','buy',type='limit',qty=1,limit_price=6)
        # No recurring user authority blocks even otherwise affordable orders.
        self.assertEqual(self.web._order_check(order),'pocket_recurring_consent_required')
        state=self.web.prepare_on();self.web.turn_on(state['review_digest'],True)
        self.assertEqual(self.web._order_check(order),'')
        self.client.list_open_orders=lambda:(object(),)
        self.assertEqual(self.web._order_check(order),'pocket_pending_orders')
        self.client.list_open_orders=lambda:()
        self.client.get_account=lambda **kw:AccountSnapshot(1,62.8,1)
        self.assertEqual(self.web._order_check(order),'pocket_budget_exceeded')
        self.client.get_account=lambda **kw:AccountSnapshot(10000,10000,10000)
        large=replace(order,qty=10)
        self.assertEqual(self.web._order_check(large),'pocket_budget_exceeded')

    def test_changed_binding_revokes_recurring_start_before_session(self):
        state=self.web.prepare_on();self.web.turn_on(state['review_digest'],True)
        path=self.app/'config.operating.json';value=json.loads(path.read_text())
        value['strategy']['stop_loss_pct']=.04;path.write_text(json.dumps(value),encoding='utf-8')
        self.web.schedule.tick(lambda:False,lambda:'')
        self.assertFalse(self.web.schedule.status()['enabled'])
        self.assertFalse(self.web.service.gate.submission_enabled)


if __name__=='__main__':unittest.main()
