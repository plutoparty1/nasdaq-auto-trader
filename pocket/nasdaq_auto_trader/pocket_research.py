"""Bounded parameter research using real technical rules, integer budget and fees.

Research is isolated from live authority. No broker or arbitrary-code entry point.
An independent historical screen is not proof of live profitability.
"""
from __future__ import annotations
import math
import hashlib
import json
from dataclasses import asdict,replace
from statistics import median
from .backtest import Backtester
from .backtest_costs import BacktestCosts
from .pocket_policy import BudgetRiskManager,POCKET_MAX_OPEN_POSITIONS,cents
from .strategy import TechnicalStrategy

MIN_TRAIN=126
EMBARGO=20
WARMUP=64
TEST_BARS=126
MIN_BARS=MIN_TRAIN+EMBARGO+WARMUP+TEST_BARS
DEVELOPMENT_FOLDS=3
MIN_CLOSED_TRADES=3
DRAWDOWN_CAP_PCT=10.0
EPSILON=1e-9
RESEARCH_PROTOCOL="composite-ranking-efficiency-holdout-v4"
LEGACY_PORTFOLIO_POLICY="legacy_exposure_limits"
CASH_ONLY_PORTFOLIO_POLICY="settled_cash_only"


def portfolio_policy_mode(risk):
    return CASH_ONLY_PORTFOLIO_POLICY if getattr(risk,'cash_only_portfolio',False) is True else LEGACY_PORTFOLIO_POLICY

class ResearchCosts(BacktestCosts):
    def fee(self,notional):return cents(super().fee(notional),up=True)

class TemporalStrategy:
    def __init__(self,config,warmup):self.strategy=TechnicalStrategy(config);self.warmup=warmup
    def decide(self,symbol,bars,position):
        from .models import TradeDecision
        if len(bars)<=self.warmup:return TradeDecision(symbol,'hold',0,bars[-1].close,['research_warmup'])
        return self.strategy.decide(symbol,bars,position)


def _development_windows(train_end):
    """Half-open scoring windows with a strictly earlier indicator warmup."""
    scored=train_end-WARMUP
    return tuple((WARMUP+scored*i//DEVELOPMENT_FOLDS,
                  WARMUP+scored*(i+1)//DEVELOPMENT_FOLDS)
                 for i in range(DEVELOPMENT_FOLDS))


def _execution_metrics(net_pnl, traded_notional, fees):
    """Marked net profit divided by both sides' executed value, after fill costs."""
    return {
        'net_pnl_usd': net_pnl,
        'traded_notional_usd': traded_notional,
        'simulated_fees_usd': fees,
        'net_pnl_per_traded_dollar_pct': 100 * net_pnl / traded_notional if traded_notional > 0 else None,
    }


def _improves_efficiency(candidate, baseline):
    efficiency = candidate['net_pnl_per_traded_dollar_pct']
    baseline_efficiency = baseline['net_pnl_per_traded_dollar_pct']
    if efficiency is None:
        return False
    if baseline_efficiency is None:
        return efficiency > EPSILON
    return efficiency - baseline_efficiency > EPSILON


def _summarize_development(folds):
    # Each fold starts in cash; a compounded curve would imply a carried
    # portfolio that was never simulated. Preserve the existing metric keys.
    return {'return_pct':median(row['return_pct'] for row in folds),
            'drawdown_pct':max(row['drawdown_pct'] for row in folds),
            **_execution_metrics(math.fsum(row['net_pnl_usd'] for row in folds),
                                 math.fsum(row['traded_notional_usd'] for row in folds),
                                 math.fsum(row['simulated_fees_usd'] for row in folds)),
            **{key:sum(row[key] for row in folds) for key in
               ('closed_trades','fills','rejections','ranking_cycles','selected_cycles')}}


def _compare_development(folds, incumbent):
    return_deltas=[row['return_pct']-base['return_pct'] for row,base in zip(folds,incumbent,strict=True)]
    utility_deltas=[delta-row['drawdown_pct']+base['drawdown_pct']
                    for delta,row,base in zip(return_deltas,folds,incumbent,strict=True)]
    active=sum(row['closed_trades']>0 for row in folds)
    improved=sum(delta>EPSILON for delta in utility_deltas)
    worst_drawdown=max(row['drawdown_pct'] for row in folds)
    incumbent_drawdown=max(row['drawdown_pct'] for row in incumbent)
    reasons=[]
    if active<2 or sum(row['closed_trades'] for row in folds)<MIN_CLOSED_TRADES:
        reasons.append('development_trade_sample_insufficient')
    if improved<2 or min(utility_deltas)<-EPSILON or median(return_deltas)<=EPSILON:
        reasons.append('development_improvement_inconsistent')
    if worst_drawdown>min(DRAWDOWN_CAP_PCT,incumbent_drawdown)+EPSILON:
        reasons.append('development_drawdown_exceeds_limit')
    return {'passed':not reasons,'reasons':reasons,'active_folds':active,
            'improved_folds':improved,'return_delta_pp_by_fold':return_deltas,
            'risk_adjusted_delta_pp_by_fold':utility_deltas,
            'median_risk_adjusted_delta_pp':median(utility_deltas),
            'worst_risk_adjusted_delta_pp':min(utility_deltas)}


def evaluate(data,config,settings,fees,feedback=None,*,snapshot=None,resolution=None,capital_usd=None):
    if not data:return {'status':'blocked','reason':'research_data_unavailable','eligible_for_live':False}
    if (snapshot is None) != (resolution is None):
        raise ValueError('composite_replay_contract_incomplete')
    coverage={symbol:len({bar.timestamp for bar in bars}) for symbol,bars in data.items()}
    excluded={symbol:{'reason':'research_history_insufficient','available_bars':count,
                      'required_bars':MIN_BARS} for symbol,count in coverage.items() if count<MIN_BARS}
    # A recent listing must not shorten every mature symbol's train/test window.
    # Exclusion is disclosed as a research selection limitation, never live authority.
    data={symbol:bars for symbol,bars in data.items() if symbol not in excluded}
    coverage_report={'history_bars':coverage,'excluded_symbols':excluded,'included_symbols':sorted(data)}
    if not data:
        return {'status':'blocked','reason':'research_history_insufficient',
                'available_bars':max(coverage.values(),default=0),'required_bars':MIN_BARS,
                'eligible_for_live':False,**coverage_report}
    shared=set.intersection(*(set(bar.timestamp for bar in bars) for bars in data.values()))
    stamps=sorted(shared)
    if len(stamps)<MIN_BARS:
        return {'status':'blocked','reason':'research_history_insufficient','available_bars':len(stamps),
                'required_bars':MIN_BARS,'eligible_for_live':False,**coverage_report}
    aligned={symbol:[bar for bar in bars if bar.timestamp in shared] for symbol,bars in data.items()}
    for bars in aligned.values():
        if [b.timestamp for b in bars]!=stamps:raise ValueError('research_history_not_aligned')
    policy_mode=portfolio_policy_mode(config.risk)
    cash_only=policy_mode==CASH_ONLY_PORTFOLIO_POLICY
    if cash_only and config.risk.max_total_exposure_pct is not None:
        raise ValueError('cash_only_research_aggregate_limit_invalid')
    # Reserve one untouched test interval before choosing any candidate.
    train_end=len(stamps)-EMBARGO-WARMUP-TEST_BARS
    test_start=train_end+EMBARGO
    # Offline callers may use the saved synthetic seed. Scheduled production
    # research always supplies its fresh cash-plus-holdings capital explicitly.
    capital=settings.capital_usd if capital_usd is None else capital_usd
    if not math.isfinite(capital) or capital <= 0:
        return {'status':'blocked','reason':'research_account_capital_unavailable','eligible_for_live':False}
    minimum_fee=max(fees.minimum_fee_usd,config.risk.estimated_roundtrip_minimum_cost_usd/2)
    costs=ResearchCosts(commission_pct=fees.commission_rate+fees.tax_rate,
        minimum_commission=minimum_fee,slippage_bps=settings.slippage_pct*100,quantity_step=1)
    risk=BudgetRiskManager(config.risk,settings)
    replay_book={}
    if cash_only:
        from .pocket_replay import CashOnlyReplayBook
        if risk.config.max_total_exposure_pct is not None:
            raise ValueError('cash_only_research_sizing_policy_invalid')
        replay_book={'execution_book_type':CashOnlyReplayBook,
            'on_book_created':lambda book:setattr(book,'entry_risk',risk.config)}
    def run(strategy,data):
        technical=TemporalStrategy(strategy,WARMUP)
        selector=None
        select=None
        if snapshot is not None:
            from .pocket_replay import RankedEntrySelector
            selector=RankedEntrySelector(snapshot,resolution,technical,config.risk,settings)
            scored_start=next(iter(data.values()))[WARMUP].timestamp

            def select(histories,positions,account,timestamp):
                # Warmup warms only the causal indicators/history, not a
                # portfolio or the count of measured ranking evaluations.
                return selector(histories,positions,account,timestamp) if timestamp>=scored_start else ()
        result=Backtester(technical,risk,
            costs=costs,max_trade_risk_pct=risk.config.risk_per_trade_pct if cash_only else config.risk.risk_per_trade_pct,
            max_total_position_pct=config.risk.max_total_exposure_pct,
            entry_selector=select,max_buys_per_cycle=1,**replay_book).run(data,capital)
        closed=sum(t.side=='sell' for t in result.trades)
        metrics = _execution_metrics(result.ending_value - result.starting_cash,
                                     math.fsum(fill.notional for fill in result.trades),
                                     math.fsum(fill.fee for fill in result.trades))
        return {'return_pct':result.return_pct,'drawdown_pct':abs(result.max_drawdown_pct), **metrics,
                'closed_trades':closed,'fills':len(result.trades),'rejections':len(result.rejections),
                'ranking_cycles':selector.evaluations if selector else 0,
                'selected_cycles':selector.selected_cycles if selector else 0}
    windows=_development_windows(train_end)
    development_data=[{s:bars[start-WARMUP:stop] for s,bars in aligned.items()}
                      for start,stop in windows]
    incumbent_folds=[run(config.strategy,window) for window in development_data]
    incumbent_parameters=asdict(config.strategy)
    incumbent={'parameters':incumbent_parameters,'development':_summarize_development(incumbent_folds),
               'folds':incumbent_folds,'comparison':None}
    candidates=[incumbent]
    # Declare the small fixed grid, then compare every challenger on the same
    # disjoint development periods. The holdout is not used for this ranking.
    strategy = config.strategy
    grid = [(fast, slow, score) for fast, slow in [(strategy.sma_fast, strategy.sma_slow), (5, 20), (10, 30)]
            for score in sorted({strategy.buy_score, max(3, strategy.buy_score - 1)})]
    # Test one stronger signal at the incumbent moving averages to evaluate
    # whether avoiding marginal entries earns more per dollar traded.
    grid.append((strategy.sma_fast, strategy.sma_slow, strategy.buy_score + 1))
    for fast, slow, score in dict.fromkeys(grid):
        candidate = replace(strategy, sma_fast=fast, sma_slow=slow, buy_score=score)
        if candidate == strategy:
            continue
        folds = [run(candidate, window) for window in development_data]
        summary = _summarize_development(folds)
        comparison = _compare_development(folds, incumbent_folds)
        if not _improves_efficiency(summary, incumbent['development']):
            comparison['reasons'].append('development_execution_efficiency_not_improved')
            comparison['passed'] = False
        candidates.append({'parameters': asdict(candidate), 'development': summary,
                           'folds': folds, 'comparison': comparison})
    challengers=[row for row in candidates[1:] if row['comparison']['passed']]
    winner=max(challengers,key=lambda row:(row['comparison']['median_risk_adjusted_delta_pp'],
        row['comparison']['worst_risk_adjusted_delta_pp'],-row['development']['drawdown_pct']),default=incumbent)
    selected_challenger=winner is not incumbent

    # One fixed final period per search. Never try a runner-up, change the
    # parameter choice, or rerank after observing the final period.
    holdout={s:bars[test_start:] for s,bars in aligned.items()}
    from .strategy_config import StrategyConfig
    baseline=run(config.strategy,holdout)
    measured=run(StrategyConfig(**winner['parameters']),holdout) if selected_challenger else baseline
    improvement=measured['return_pct']-baseline['return_pct']
    holdout_reasons=[]
    if not selected_challenger:holdout_reasons.append('no_stable_development_challenger')
    if measured['closed_trades']<MIN_CLOSED_TRADES:holdout_reasons.append('holdout_trade_sample_insufficient')
    if measured['return_pct']<=EPSILON or improvement<=EPSILON:holdout_reasons.append('holdout_return_not_improved')
    if selected_challenger and not _improves_efficiency(measured, baseline):
        holdout_reasons.append('holdout_execution_efficiency_not_improved')
    if measured['drawdown_pct']>min(DRAWDOWN_CAP_PCT,baseline['drawdown_pct'])+EPSILON:
        holdout_reasons.append('holdout_drawdown_exceeds_limit')
    evidence=not holdout_reasons
    serial=json.dumps({s:[asdict(b) for b in bars] for s,bars in aligned.items()},sort_keys=True)
    return {'status':'completed','protocol':RESEARCH_PROTOCOL if snapshot else 'technical-integer-budget-efficiency-holdout-v3',
        'portfolio_policy_mode':policy_mode,
        'portfolio_policy':{'position_limit':None if cash_only or snapshot is None else POCKET_MAX_OPEN_POSITIONS,
            'total_exposure_limit_pct':config.risk.max_total_exposure_pct,
            'single_position_limit_pct':risk.config.max_position_pct,
            'per_order_cap_usd':risk.config.max_order_notional,
            'trade_risk_pct':risk.config.risk_per_trade_pct if cash_only else config.risk.risk_per_trade_pct,
            'cash_buffer_pct':risk.config.min_cash_buffer_pct,
            'opening_fill_cash_recheck':cash_only},
        'data_sha256':hashlib.sha256(serial.encode()).hexdigest(),'search_candidates':len(candidates),
        **coverage_report,
        'development_end':stamps[train_end-1],'embargo_bars':EMBARGO,'test_start':stamps[test_start+WARMUP],
        'test_end':stamps[-1],'test_bars':TEST_BARS,'capital_usd':capital,
        'parameters':winner['parameters'],'development':winner['development'],'holdout':measured,
        'development_summary_scope':'median return and worst drawdown across independent portfolio resets; fill counts, executed amounts and marked net profit summed; pooled efficiency = 100 × marked net profit / combined buy and sell notional',
        'development_windows':[{'warmup_start':stamps[start-WARMUP],'scored_start':stamps[start],
            'scored_end':stamps[stop-1],'scored_bars':stop-start} for start,stop in windows],
        'development_candidates':candidates,'development_challenger_selected':selected_challenger,
        'baseline_holdout':baseline,'improvement_percentage_points':improvement,
        'historical_screen_passed':evidence,'eligible_for_live':False,
        'holdout_reasons':holdout_reasons,
        'research_recommendation':'forward_shadow_review_only' if evidence else 'retain_incumbent',
        'ranking_contract':{'strategy_digest':resolution.spec_digest,'universe_checksum':snapshot.checksum,
            'universe_effective_date':snapshot.effective_date.isoformat(),'symbols':len(snapshot.symbols)} if snapshot else None,
        'pending_requirements':['point_in_time_membership_and_liquidity','intraday_quote_and_execution_replay',
            'independent_forward_paper_and_shadow_observations','explicit_review_of_changed_trading_terms'],
        'feedback':feedback or {},'costs':{'commission_pct':fees.commission_rate,'minimum_fee_usd':minimum_fee,
            'roundtrip_minimum_cost_floor_usd':config.risk.estimated_roundtrip_minimum_cost_usd,
            'sell_tax_pct':fees.tax_rate,'slippage_pct':settings.slippage_pct,'integer_shares':True},
        'limitations':['current membership, liquid shortlist and history-length exclusions create survivorship/selection bias',
            'daily next-bar fills cannot establish intraday quote execution or protective exits',
            'each replay window starts entirely in simulated cash; actual broker settlement timing and open orders are not simulated',
            'rolling holdout reused by scheduled research is not independent forward evidence'],
        'scope':'production ranking composed with technical entry/exit and integer budget when ranking_contract is present; fixed capital and reviewed fee assumptions; sell tax charged conservatively on both sides; no live promotion'}
