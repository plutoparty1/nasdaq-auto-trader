"""Read-only off-hours jobs, isolated research evidence and daily reporting."""
from __future__ import annotations
import html
import json
import threading
import time
from dataclasses import replace
from datetime import UTC,datetime,timedelta
from pathlib import Path
from .market_hours import regular_market_session,latest_completed_market_date

class BackgroundJobs:
    def __init__(self,web):
        self.web=web
        self.root=web.service.runtime.state_root/'research'
        self.root.mkdir(parents=True,exist_ok=True)
        self.path=self.root/'jobs.json'
        self.thread=None;self.next_attempt=0;self.lock=threading.RLock()
        try:self.state=json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError,ValueError):self.state={}
    def status(self):
        with self.lock:return {'enabled':True,'running':bool(self.thread and self.thread.is_alive()),**self.state}
    def save(self,**values):
        with self.lock:
            self.state.update(values)
            temp=self.path.with_suffix('.tmp');temp.write_text(json.dumps(self.state,ensure_ascii=False,indent=2),encoding='utf-8');temp.replace(self.path)
    def tick(self):
        from .pocket_research import RESEARCH_PROTOCOL, LEGACY_PORTFOLIO_POLICY, portfolio_policy_mode
        now=datetime.now(UTC)
        if time.monotonic()<self.next_attempt:return
        if self.thread and self.thread.is_alive():return
        day=latest_completed_market_date(now)
        previous_result=self.state.get('result')
        runtime_risk=getattr(self.web.service.runtime.config,'risk',None)
        research_current=(self.state.get('completed_market_date')==day and
                          self.state.get('directory_checked_date')==now.date().isoformat() and
                          isinstance(previous_result,dict) and previous_result.get('protocol')==RESEARCH_PROTOCOL and
                          previous_result.get('portfolio_policy_mode',LEGACY_PORTFOLIO_POLICY)==portfolio_policy_mode(runtime_risk))
        # Fee evidence has its own retry lifecycle. Completing research must not
        # suppress a failed fee refresh for the rest of the day. Only the bounded
        # read-only fee query may run during a session, never the research job.
        fees_only=regular_market_session(now).is_open or research_current
        if fees_only and not self._fee_refresh_due(now):
            self.next_attempt=time.monotonic()+60
            return
        self.next_attempt=time.monotonic()+900
        self.thread=threading.Thread(target=self.refresh_settled_fees if fees_only else self.run,
            name='nasdaq-readonly-fees' if fees_only else 'nasdaq-readonly-research',daemon=True);self.thread.start()
    def _fee_refresh_due(self,now):
        from .settled_fee_collection import fee_cache_path
        from .settled_fee_observations import load_fee_observations
        from .live_authorization import broker_authorization_digest
        runtime=self.web.service.runtime
        observed=load_fee_observations(fee_cache_path(runtime),broker_authorization_digest(runtime.config),now)
        return observed is None or not timedelta(0)<=now-observed.checked_at<timedelta(hours=24)
    def refresh_settled_fees(self):
        self.web.health.mark('settled_fees','running')
        try:
            from .settled_fee_collection import refresh_fee_observations
            observed=refresh_fee_observations(self.web.service.runtime)
            self.save(settled_fees=observed.summary())
            self.web.health.mark('settled_fees',details={'trades':len(observed.trades)})
            return True
        except Exception as fee_error:
            self.web.health.error('settled_fees',fee_error)
            from .settled_fee_observations import FeeObservationError
            self.save(settled_fees={'status':'refresh_failed; new buys require fresh evidence',
                'error_type':type(fee_error).__name__,
                'validation_code':str(fee_error) if isinstance(fee_error,FeeObservationError) else None})
            return False
    def run(self):
        now=datetime.now(UTC);day=latest_completed_market_date(now)
        self.save(status='running',started_at=now.isoformat(),last_error=None)
        feedback=None
        try:
            runtime=self.web.service.runtime
            self.refresh_settled_fees()
            if (runtime.app_dir/'universe-policy.json').exists() and self.state.get('directory_checked_date')!=now.date().isoformat():
                from .pocket_universe import refresh_directory
                info=refresh_directory(runtime.app_dir/'universe.json',now)
                self.save(directory=info,directory_checked_date=now.date().isoformat())
            from .production_checks import make_client
            from .production_fees import load_fee_schedule
            from .quant_data.universe_snapshot import load_default_universe
            from .learning_data import collect_completed_learning_bars
            from .pocket_research import evaluate
            from .quant_data.symbol_selector import resolve_strategy,StrategyResolutionBlock
            reader=make_client(replace(runtime,config=replace(runtime.config,kis=replace(runtime.config.kis,timeout=10))),read_only=True)
            snapshot=load_default_universe()
            account=reader.get_account(refresh=True)
            settings=self.web.settings()
            capital=settings.capital_for(account)
            feedback=self.operating_feedback(day,settings)
            symbols=reader.get_liquid_overseas_symbols({s.symbol for s in snapshot.symbols},settings.shortlist_limit,
                min_price=settings.min_price_usd,
                max_price=min(settings.max_price_usd,capital*runtime.config.risk.max_position_pct))
            fees=load_fee_schedule(runtime)
            if not fees:raise ValueError('reviewed_costs_required')
            from .pocket_market import CachedMarket
            history=CachedMarket(reader,settings,capital*runtime.config.risk.max_position_pct)
            history.start_cycle(300)
            bars=collect_completed_learning_bars(replace(runtime.config,symbols=list(symbols),bar_limit=500),history,now)
            # Resolve the actual operating champion, never the highest-scoring
            # nonlive candidate that happens to be in the registry.
            resolution=resolve_strategy('live',runtime.paths)
            if isinstance(resolution,StrategyResolutionBlock):
                raise ValueError('research_operating_strategy_unavailable')
            result=evaluate(bars,runtime.config,settings,fees,feedback,capital_usd=capital,
                            snapshot=snapshot,resolution=resolution)
            # Blocked replays still retain the evidence describing actual operation.
            result['feedback']=feedback
            result['exit_policy_validation_scope']='Research replay does not simulate the persistent multi-session holding policy. Do not use its returns as evidence for that policy.'
            temp=self.root/'latest-result.tmp';temp.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');temp.replace(self.root/'latest-result.json')
            self.save(status=result['status'],completed_market_date=day if result['status']=='completed' else None,
                finished_at=datetime.now(UTC).isoformat(),result=result)
            self.web.health.mark('research',result['status'],{'symbols':len(symbols)})
        except Exception as exc:
            self.web.health.error('research',exc)
            self.save(status='retry_wait',last_error={'type':type(exc).__name__,'reason':getattr(exc,'reason','readonly_job_failed')},finished_at=datetime.now(UTC).isoformat())
        finally:
            self.report(day,feedback)
    def operating_feedback(self,day,settings):
        from .pocket_policy import BudgetRiskManager, POCKET_MAX_OPEN_POSITIONS
        from .pocket_research_feedback import collect_operations_feedback
        manager=BudgetRiskManager(self.web.service.runtime.config.risk,settings)
        # Copy one coherent account snapshot, then release the web lock before
        # reading the audit tail and opening the attempt ledger read-only.
        with self.web.lock:
            state={'account_budget':self.web._budget_view(manager),'last_scan':self.web.last_scan,
                   'error':self.web.error,'positions':list(self.web.positions),
                   'open_orders':list(self.web.open_orders),'trades':list(self.web.trades),
                   'settings':{'min_price_usd':settings.min_price_usd}}
            account_id=self.web.account_id
        return collect_operations_feedback(self.root.parent,state,now=datetime.now(UTC),market_date=day,
            account_id=account_id,
            position_limit=None if manager.config.cash_only_portfolio is True else POCKET_MAX_OPEN_POSITIONS)
    def report(self,day,feedback=None):
        try:
            if feedback is None:
                feedback=self.operating_feedback(day,self.web.settings())
            selection=getattr(self.web.service.controller,'last_selection_report',None)
            report={'market_date':day,'written_at':datetime.now(UTC).isoformat(),
                'cash_usd':self.web.account.cash if self.web.account else None,
                'positions':len(self.web.positions),'open_orders':len(self.web.open_orders),
                'broker_reported_fills':len(self.web.trades),'runtime_error':self.web.error,
                'selection_status':selection.status if selection else 'not_evaluated',
                'selection_reasons':list(selection.blocked_reasons) if selection else [],'research':self.status(),
                'operations_feedback':feedback,
                'cashflow_performance':self.web.store.cashflow_performance(self.web.account_id,self.web.account.equity,datetime.now(UTC)) if self.web.account else None,
                'equity_change_scope':'account value minus registered external USD cash flows; unregistered flows and other trades remain included'}
            path=self.root/f'daily-{day}.json'
            temp=path.with_suffix('.tmp');temp.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');temp.replace(path)
            rendered='<!doctype html><meta charset="utf-8"><title>나스닥 일일 운영 보고서</title><body style="font-family:Malgun Gothic,sans-serif;max-width:1000px;margin:40px auto"><h1>'+html.escape(day)+' 운영 보고서</h1><pre style="white-space:pre-wrap">'+html.escape(json.dumps(report,ensure_ascii=False,indent=2))+'</pre></body>'
            temp=self.root/'latest-daily.tmp';temp.write_text(rendered,encoding='utf-8');temp.replace(self.root/'latest-daily.html')
            self.web.health.mark('daily_report')
        except Exception as exc:self.web.health.error('daily_report',exc)
