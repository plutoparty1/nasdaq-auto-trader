"""Offline regressions for the 2026-10 production release. No live orders."""
from __future__ import annotations

import http.client
import itertools
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.engine_errors import PreOrderCycleError
from nasdaq_auto_trader.models import AccountSnapshot, Bar, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.pocket_health import HealthLog
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_market import CachedMarket
from nasdaq_auto_trader.pocket_policy import BudgetRiskManager, PocketSettings
from nasdaq_auto_trader.pocket_schedule import RecurringOperation
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.pocket_universe import parse_directory, refresh_directory
from nasdaq_auto_trader.production_sizing import candidate_configuration
from nasdaq_auto_trader.risk import RiskConfig

NOW = datetime(2026, 10, 16, 15, tzinfo=UTC)


def directory():
    symbols=['Z'+''.join(chars) for chars in itertools.islice(itertools.product('ABCDEFGHIJKLMNOPQRSTUVWXYZ',repeat=3),510)]
    rows=['Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares']
    rows += [s+'|Example Common Stock|Q|N|N|100|N|N' for s in symbols]
    rows += ['BADT|Test|Q|Y|N|100|N|N','BADE|ETF|Q|N|N|100|Y|N',
             'BADF|Deficient|Q|N|D|100|N|N','BADW|Example Warrants|Q|N|N|100|N|N',
             'BADU|Example Units|Q|N|N|100|N|N','B.P|Preferred|Q|N|N|100|N|N']
    rows += ['File Creation Time: 101620261730|||||||']
    return '\n'.join(rows)


class ReleaseSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='nasdaq-release-test-')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=PocketStore(self.root/'store')
        self.policy=PocketSettings()
        self.risk=RiskConfig(max_position_pct=.30,max_total_exposure_pct=.30,
            min_order_notional=0,max_order_notional=35,integer_quantity_enabled=True,
            allow_additional_buy=False,estimated_roundtrip_cost_pct=.008,
            estimated_roundtrip_minimum_cost_usd=.04,estimated_sell_tax_pct=.0001)

    def consent(self,identity='p1',now=NOW):
        return {'consent_id':identity,'started_at':now.isoformat(),
                'expires_at':(now+timedelta(days=30)).isoformat()}

    def test_candidate_preserves_stricter_user_limits(self):
        config=AppConfig(risk=replace(self.risk,max_position_pct=.05,risk_per_trade_pct=.004,min_order_notional=7),
                         strategy=replace(AppConfig().strategy,stop_loss_pct=.08))
        actual,settings=candidate_configuration(config,TradingSettings())
        self.assertEqual(actual.risk.max_position_pct,.05)
        self.assertEqual(actual.risk.risk_per_trade_pct,.004)
        self.assertEqual(actual.risk.min_order_notional,7)
        self.assertEqual(actual.strategy.stop_loss_pct,.08)
        self.assertFalse(settings.daily_forced_order_enabled)

    def test_buying_shares_does_not_become_an_account_loss(self):
        from nasdaq_auto_trader.production_account import usd_account_snapshot
        self.store.observe('a',AccountSnapshot(60,60,60),NOW)
        self.store.begin_period('a',self.consent(),60)
        after=usd_account_snapshot(AccountSnapshot(48,48,48),{'T':Position('T',2,12,6)},'USD')
        self.assertEqual(after.equity,60)
        self.assertEqual(self.store.loss_block('a',after.equity,60,NOW),'')

    def test_unpriced_holdings_cannot_be_guessed_as_zero(self):
        from nasdaq_auto_trader.production_account import usd_account_snapshot
        from nasdaq_auto_trader.brokers.common import BrokerRequestError
        for value in (0,-1,float('nan'),float('inf')):
            with self.assertRaises(BrokerRequestError):
                usd_account_snapshot(AccountSnapshot(48,48,48),{'T':Position('T',2,value,6)},'USD')
        with self.assertRaises(BrokerRequestError):
            usd_account_snapshot(AccountSnapshot(48,48,48),{},'JPY')

    def test_actual_readonly_client_counts_cash_and_stock_value(self):
        from nasdaq_auto_trader.production_checks import ProductionReadOnlyClient
        from nasdaq_auto_trader.broker import KISCredentials
        client=ProductionReadOnlyClient(KISCredentials('sandbox','sandbox','00000000'))
        client._inquire_present_balance=lambda **kw:{'output2':[{'crcy_cd':'USD','frcr_dncl_amt_2':'48','frcr_buy_amt_smtl':'0','frcr_sll_amt_smtl':'0'}],'output3':{'tot_loan_amt':'0'}}
        client._inquire_balance=lambda **kw:{'output1':[{'ovrs_pdno':'T','ovrs_cblc_qty':'2','ovrs_stck_evlu_amt':'12','pchs_avg_pric':'6'}]}
        self.assertEqual(client.get_account(refresh=True),AccountSnapshot(48,60,48))

    def test_integer_sizing_tracks_deposits_within_risk_and_order_caps(self):
        manager=BudgetRiskManager(self.risk,self.policy)
        decision=TradeDecision('TEST','buy',8,6,[],.18)
        quantities=[]
        for equity in (self.policy.capital_usd,1000,100000):
            order=manager.build_order(decision,AccountSnapshot(equity,equity,equity),None,6)
            self.assertIsNotNone(order)
            quantities.append(order.qty)
            self.assertEqual(order.qty,int(order.qty))
            self.assertLessEqual(order.qty*6+max(order.qty*6*.008,.04)+order.qty*6*.0001,
                                 equity*.30)
            self.assertLessEqual(order.qty*6,35)
        self.assertLess(quantities[0],quantities[1])
        self.assertEqual(quantities[1],quantities[2])

    def test_position_cap_reserves_fees_at_rounding_boundary(self):
        # $18.18 is inside a $18.2 cap, but its costs are outside it.
        capital=18.2/.30
        order=BudgetRiskManager(self.risk,self.policy).build_order(
            TradeDecision('TEST','buy',9,18.18,[],.1),AccountSnapshot(capital,capital,capital),None,18.18)
        self.assertIsNone(order)

    def test_cents_rounding_does_not_exceed_trade_loss_budget(self):
        from nasdaq_auto_trader.pocket_policy import cents
        manager=BudgetRiskManager(self.risk,self.policy)
        decision=TradeDecision('T','buy',9,7.9,[],7.9*.03)
        capital=60.56
        order=manager.build_order(decision,AccountSnapshot(capital,capital,capital),None,7.9)
        self.assertEqual(order.qty,1)
        amount=order.qty*7.9
        actual_risk=order.qty*decision.risk_per_share+2*cents(max(amount*.003,.02),up=True)+cents(amount*.0001,up=True)+amount*.002
        self.assertLessEqual(actual_risk,capital*.01)

    def test_minimum_order_and_minimum_commission_are_enforced(self):
        for risk in (replace(self.risk,min_order_notional=50),
                     replace(self.risk,estimated_roundtrip_minimum_cost_usd=2)):
            self.assertIsNone(BudgetRiskManager(risk,self.policy).build_order(
                TradeDecision('TEST','buy',9,6,[],.18),AccountSnapshot(60,60,60),None,6))

    def test_price_band_and_sells(self):
        manager=BudgetRiskManager(self.risk,self.policy)
        for price in (1,4.99,20.01,100):
            self.assertIsNone(manager.build_order(TradeDecision('T','buy',9,price,[],.01),AccountSnapshot(60,60,60),None,price))
        sell=manager.build_order(TradeDecision('T','sell',99,1),AccountSnapshot(0,3,0),Position('T',3,3,5),1)
        self.assertEqual(sell.qty,3)

    def test_attempts_survive_restart_and_distinguish_cycles(self):
        self.assertTrue(self.store.claim_buy('a','2026-10-16','T',NOW,intent='T:1'))
        self.assertFalse(self.store.claim_buy('a','2026-10-16','T',NOW,intent='T:1'))
        self.assertTrue(PocketStore(self.root/'store').claim_buy('a','2026-10-16','T',NOW,intent='T:2'))
        self.assertFalse(self.store.claim_buy('a','2026-10-16','U',NOW,intent='U:3'))
        self.assertTrue(self.store.claim_buy('b','2026-10-16','T',NOW,intent='T:3'))

    def test_legacy_attempts_count_toward_new_daily_limit(self):
        self.assertTrue(self.store.claim_buy('a','2026-10-16','T',NOW))
        self.assertTrue(self.store.claim_buy('a','2026-10-16','U',NOW,intent='U:2'))
        self.assertFalse(self.store.claim_buy('a','2026-10-16','V',NOW,intent='V:3'))

    def test_concurrent_attempt_reservations_are_atomic(self):
        barrier=threading.Barrier(8)
        results=[]
        def reserve(i):
            barrier.wait()
            results.append(PocketStore(self.root/'store').claim_buy('a','2026-10-16','T',NOW,intent=str(i)))
        threads=[threading.Thread(target=reserve,args=(i,)) for i in range(8)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(10)
        self.assertEqual(sum(results),2)

    def test_period_baseline_survives_restart_and_recovery(self):
        self.store.observe('a',AccountSnapshot(60,60,60),NOW)
        self.store.begin_period('a',self.consent(),60)
        self.assertEqual(self.store.loss_block('a',56,60,NOW),'pocket_loss_or_period_limit')
        restarted=PocketStore(self.root/'store');restarted.period_id='p1'
        restarted.begin_period('a',self.consent(),100)
        self.assertEqual(restarted.loss_block('a',100,60,NOW),'pocket_loss_or_period_limit')
        with restarted.db() as db:
            self.assertEqual(db.execute('SELECT equity FROM periods').fetchone()[0],60)

    def test_rearming_cannot_extend_period_or_erase_halt(self):
        self.store.observe('a',AccountSnapshot(60,60,60),NOW)
        self.store.begin_period('a',self.consent(),60)
        self.store.loss_block('a',56,60,NOW)
        period=self.store.active_period('a',NOW+timedelta(days=1))
        schedule=RecurringOperation(self.root/'consent.json',None,clock=lambda:NOW+timedelta(days=1))
        value=schedule.arm({},period=period)
        self.assertEqual(value['expires_at'],self.consent()['expires_at'])
        self.store.begin_period('a',value,100)
        self.assertEqual(self.store.period_id,'p1')
        self.assertEqual(self.store.loss_block('a',100,60,NOW+timedelta(days=1)),'pocket_loss_or_period_limit')

    def test_period_renewal_requires_new_explicit_consent_after_expiry(self):
        self.store.observe('a',AccountSnapshot(60,60,60),NOW)
        self.store.begin_period('a',self.consent(),60)
        later=NOW+timedelta(days=31)
        self.assertEqual(self.store.loss_block('a',60,60,later),'pocket_period_expired')
        self.assertIsNone(self.store.active_period('a',later))
        self.store.observe('a',AccountSnapshot(60,60,60),later)
        self.store.begin_period('a',self.consent('p2',later),60)
        self.assertEqual(self.store.loss_block('a',60,60,later),'')

    def test_goal_change_does_not_revoke_trading_consent(self):
        web=LiveWebService(self.root/'web')
        web.schedule=SimpleNamespace(revoke=Mock(),status=lambda:{'enabled':True})
        before=web.settings().trading_terms()
        web.configure({'goal_krw':2000})
        self.assertEqual(web.settings().goal_krw,2000)
        self.assertEqual(web.settings().trading_terms(),before)
        web.schedule.revoke.assert_not_called()
        web.configure({'budget_krw':90000})
        web.schedule.revoke.assert_called_once()

    def test_temporary_preorder_errors_retain_consent(self):
        for exc in (PreOrderCycleError('read_failed'),TimeoutError(),ConnectionError()):
            web=LiveWebService(self.root/type(exc).__name__)
            schedule=SimpleNamespace(tick=lambda *a:None,revoke=Mock())
            web.schedule=schedule
            web.service=SimpleNamespace(status=lambda:{},gate=SimpleNamespace(set_submission_enabled=Mock()),
                shutdown=Mock(),controller=SimpleNamespace(is_due=lambda:True,run_operating_cycle=Mock(side_effect=exc)))
            web.tick()
            schedule.revoke.assert_not_called()
            web.service.shutdown.assert_called_once()

    def test_unexpected_execution_error_revokes_consent(self):
        web=LiveWebService(self.root/'fatal')
        web.schedule=SimpleNamespace(tick=lambda *a:None,revoke=Mock())
        web.service=SimpleNamespace(status=lambda:{},gate=SimpleNamespace(set_submission_enabled=Mock()),shutdown=Mock(),
            controller=SimpleNamespace(is_due=lambda:True,run_operating_cycle=Mock(side_effect=ValueError('invalid'))))
        web.tick()
        web.schedule.revoke.assert_called_once()

    def test_off_disables_submission_before_shutdown(self):
        web=LiveWebService(self.root/'off');events=[]
        web.service=SimpleNamespace(gate=SimpleNamespace(set_submission_enabled=lambda v:events.append('gate'),
            set_entries_enabled=lambda v:events.append('entries')),shutdown=lambda:events.append('shutdown'))
        web.status=lambda:{}
        web.turn_off()
        self.assertEqual(events,['gate','entries','shutdown'])
        self.assertTrue(web.stop_requested.is_set())

    def test_status_stays_responsive_during_broker_read(self):
        web=LiveWebService(self.root/'status')
        web.status()
        acquired=threading.Event();release=threading.Event()
        def busy():
            with web.lock:acquired.set();release.wait(5)
        thread=threading.Thread(target=busy);thread.start();acquired.wait(2)
        try:
            started=time.monotonic();state=web.status()
            self.assertLess(time.monotonic()-started,.2)
            self.assertTrue(state['busy'])
        finally:release.set();thread.join(2)

    def test_health_log_does_not_persist_exception_secrets(self):
        log=HealthLog(self.root/'errors.jsonl')
        try:raise ValueError('secret-credential-and-broker-response')
        except ValueError as exc:log.error('read',exc)
        text=log.path.read_text(encoding='utf-8')
        self.assertNotIn('secret-credential',text)
        self.assertIn('ValueError',text)
        self.assertTrue(log.snapshot()['heartbeat'])

    def test_official_directory_filters_and_verifies(self):
        result=parse_directory(directory())
        self.assertEqual(len(result['symbols']),510)
        self.assertEqual(result['universe_id'],'nasdaq_all')
        self.assertFalse(any(s['symbol'].startswith('BAD') for s in result['symbols']))

    def test_official_colon_separated_creation_time(self):
        # Nasdaq's documentation and feed use mmddyyyyhh:mm.
        result=parse_directory(directory().replace('101620261730','1016202617:30'))
        self.assertEqual(result['effective_date'],'2026-10-16')
        self.assertEqual(len(result['symbols']),510)

    def test_security_type_filter_does_not_match_company_substrings(self):
        sample=directory().replace('Example Common Stock','Bright Community Technologies - Common Stock')
        self.assertEqual(len(parse_directory(sample)['symbols']),510)

    def test_directory_rejects_duplicate_and_missing_timestamp(self):
        for text in (directory().replace('ZAAA|','ZAAB|'),directory().replace('File Creation Time:','Unknown:')):
            with self.assertRaises(ValueError):parse_directory(text)

    def test_directory_rejects_stale_and_future_without_overwriting(self):
        target=self.root/'universe.json';target.write_text('previous')
        for now in (NOW+timedelta(days=9),NOW-timedelta(days=1)):
            with self.assertRaises(ValueError):refresh_directory(target,now,fetch=directory)
            self.assertEqual(target.read_text(),'previous')
        info=refresh_directory(target,NOW,fetch=directory)
        self.assertEqual(info['symbols'],510)
        self.assertEqual(json.loads(target.read_text())['effective_date'],'2026-10-16')

    def test_completed_history_cached_but_quotes_are_fresh(self):
        client=SimpleNamespace(get_stock_bars=Mock(return_value={'T':[]}),get_best_quote=Mock(return_value={'ap':6}))
        market=CachedMarket(client,self.policy,18)
        market.start_cycle()
        market.get_stock_bars(['T'],'1Day','2025-01-01','2026-10-15',100)
        market.get_stock_bars(['T'],'1Day','2025-01-01','2026-10-15',100)
        market.get_latest_quotes(['T']);market.get_latest_quotes(['T'])
        self.assertEqual(client.get_stock_bars.call_count,1)
        self.assertEqual(client.get_best_quote.call_count,2)

    def test_market_deadline_stops_additional_requests(self):
        client=SimpleNamespace(get_best_quote=Mock())
        market=CachedMarket(client,self.policy,18);market.deadline=time.monotonic()-1
        with self.assertRaises(PreOrderCycleError):market.get_best_quote('T')
        client.get_best_quote.assert_not_called()

    def test_liquidity_filter_receives_price_and_cap(self):
        client=SimpleNamespace(get_liquid_overseas_symbols=Mock(return_value=('T',)))
        market=CachedMarket(client,self.policy,18)
        self.assertEqual(market.get_liquid_overseas_symbols({'T'},8),('T',))
        client.get_liquid_overseas_symbols.assert_called_once_with({'T'},8,min_price=5,max_price=18)

    def test_evaluation_does_not_claim_an_order(self):
        from nasdaq_auto_trader.operational_signal_gate import gate_decision
        store=Mock();store.lookup_claim.return_value=None
        decision=TradeDecision('T','buy',8,6,[],.18)
        bars=[Bar('T','20261015',6,6.1,5.9,6,10000)]
        self.assertEqual(gate_decision(store,'s','v','T',bars,decision,NOW).action,'buy')
        store.lookup_claim.assert_called_once();store.claim.assert_not_called();store.complete.assert_not_called()
        self.assertEqual(gate_decision(store,'s','v','T',[],decision,NOW).action,'hold')

    def test_readonly_client_refuses_financial_post(self):
        from nasdaq_auto_trader.production_checks import ProductionReadOnlyClient
        from nasdaq_auto_trader.broker import KISCredentials
        from nasdaq_auto_trader.brokers.common import BrokerRequestError
        client=ProductionReadOnlyClient(KISCredentials('sandbox','sandbox','00000000'))
        with self.assertRaises(BrokerRequestError):
            client._open_json(Request('https://example.com/uapi/overseas-stock/v1/trading/order',data=b'{}'),'forbidden')

    def test_research_insufficient_data_blocks_live_promotion(self):
        from nasdaq_auto_trader.pocket_research import evaluate
        self.assertEqual(evaluate({},None,None,None)['eligible_for_live'],False)
        bars=[Bar('T',f'2026-10-{i:02}',6,6.1,5.9,6,1000) for i in range(1,10)]
        result=evaluate({'T':bars},None,None,None)
        self.assertEqual(result['reason'],'research_history_insufficient')

    def test_research_holdout_does_not_select_parameters(self):
        from nasdaq_auto_trader.pocket_research import evaluate
        from tests.config_engine_fixtures import compact_strategy_config
        fees=SimpleNamespace(commission_rate=.003,tax_rate=.0001,minimum_fee_usd=.02)
        config=AppConfig(risk=self.risk,strategy=compact_strategy_config())
        def bars(changed=False):
            result=[]
            for i in range(400):
                price=6+math.sin(i/6)*.5+i*.001
                if changed and i>=274:price=10-i*.005
                result.append(Bar('T',(datetime(2024,1,1)+timedelta(days=i)).date().isoformat(),price,price+.05,price-.05,price,100000))
            return result
        one=evaluate({'T':bars()},config,self.policy,fees)
        two=evaluate({'T':bars(True)},config,self.policy,fees)
        self.assertEqual(one['parameters'],two['parameters'])
        self.assertEqual(one['development'],two['development'])
        self.assertFalse(one['eligible_for_live'])
        self.assertAlmostEqual(one['capital_usd'],self.policy.capital_usd)
        self.assertEqual(one['costs']['minimum_fee_usd'],.02)

    def test_short_listing_does_not_truncate_mature_research(self):
        from nasdaq_auto_trader.pocket_research import evaluate
        from tests.config_engine_fixtures import compact_strategy_config
        fees=SimpleNamespace(commission_rate=.003,tax_rate=.0001,minimum_fee_usd=.02)
        config=AppConfig(risk=self.risk,strategy=compact_strategy_config())
        mature=[Bar('T',(datetime(2024,1,1)+timedelta(days=i)).date().isoformat(),
                    6,6.1,5.9,6,100000) for i in range(500)]
        short=[replace(bar,symbol='NEW') for bar in mature[-241:]]
        baseline=evaluate({'T':mature},config,self.policy,fees)
        result=evaluate({'NEW':short,'T':mature},config,self.policy,fees)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['data_sha256'],baseline['data_sha256'])
        self.assertEqual(result['parameters'],baseline['parameters'])
        self.assertEqual(result['excluded_symbols']['NEW']['available_bars'],241)
        self.assertEqual(result['included_symbols'],['T'])
        self.assertFalse(result['eligible_for_live'])
        blocked=evaluate({'NEW':short},config,self.policy,fees)
        self.assertEqual(blocked['status'],'blocked')
        self.assertEqual(blocked['available_bars'],241)

    def test_research_honors_observed_roundtrip_cost_floor(self):
        from nasdaq_auto_trader.pocket_research import evaluate
        from tests.config_engine_fixtures import compact_strategy_config
        bars=[Bar('T',(datetime(2024,1,1)+timedelta(days=i)).date().isoformat(),
                  6,6.1,5.9,6,100000) for i in range(400)]
        config=AppConfig(risk=replace(self.risk,estimated_roundtrip_minimum_cost_usd=.11),
                         strategy=compact_strategy_config())
        result=evaluate({'T':bars},config,self.policy,
                        SimpleNamespace(commission_rate=.003,tax_rate=.0001,minimum_fee_usd=.02))
        self.assertEqual(result['costs']['roundtrip_minimum_cost_floor_usd'],.11)
        self.assertEqual(result['costs']['minimum_fee_usd'],.055)


class ReleaseHTTPTests(unittest.TestCase):
    def test_identity_csrf_assets_and_restart(self):
        from nasdaq_auto_trader.web import PocketHTTPServer
        from nasdaq_auto_trader.pocket_watchdog import probe,request_restart
        with tempfile.TemporaryDirectory() as temp:
            web=LiveWebService(Path(temp))
            server=PocketHTTPServer(('127.0.0.1',0),web)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            server.worker=thread;web.health.mark('worker','running')
            port=server.server_address[1]
            def call(method,path,payload=None,headers=None):
                con=http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                try:
                    con.request(method,path,json.dumps(payload) if payload is not None else None,headers or {})
                    res=con.getresponse();return res.status,res.read()
                finally:con.close()
            try:
                self.assertEqual(probe(port)[0],'healthy')
                health=json.loads(call('GET','/api/health')[1])
                self.assertEqual(health['pid'],os.getpid())
                self.assertEqual(call('GET','/.env')[0],404)
                self.assertEqual(call('GET','/api/state',headers={'Host':'evil.example'})[0],403)
                self.assertEqual(call('POST','/api/server/restart',{})[0],403)
                self.assertEqual(call('GET','/')[0],200)
                self.assertTrue(request_restart(port))
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertTrue(web.stop_requested.is_set())
            finally:
                if thread.is_alive():server.shutdown()
                server.server_close()

    def test_watchdog_rejects_arbitrary_http_response(self):
        from nasdaq_auto_trader.pocket_watchdog import probe
        for value in ((200,'{}'),(404,'<html>Other server</html>'),(200,'[]')):
            with patch('nasdaq_auto_trader.pocket_watchdog.request',return_value=value):
                self.assertEqual(probe(8765)[0],'foreign')

    def test_watchdog_requires_exact_build_and_source(self):
        from nasdaq_auto_trader.pocket_watchdog import matches_release
        health={'service':'NasdaqPocket','build_id':'release-a','source_sha256':'digest-a','pid':123}
        self.assertTrue(matches_release(health,'release-a','digest-a'))
        self.assertFalse(matches_release(health,'release-b','digest-a'))
        self.assertFalse(matches_release(health,'release-a','digest-b'))
        self.assertFalse(matches_release({**health,'pid':True},'release-a','digest-a'))


if __name__=='__main__':unittest.main()
