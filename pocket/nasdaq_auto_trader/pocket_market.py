"""Bounded reads with completed daily history caching. Never caches quotes."""
from __future__ import annotations
import time
from datetime import UTC, datetime
import json
from .engine_errors import PreOrderCycleError
from .market_hours import latest_completed_market_date

class CachedMarket:
    def __init__(self,client,settings,ceiling):
        self.client,self.settings,self.ceiling=client,settings,ceiling
        self.cache={};self.deadline=0
        self.cash_universe_report = None
        self.cash_screen_cache = None
        self.cash_scan_identity = None
        self.cash_scan_queue = []
        self.cash_evaluated = set()
        self.cash_screened_at = None
        self.cash_report_path = None
    def start_cycle(self,seconds=180):self.deadline=time.monotonic()+seconds
    def _check(self):
        if self.deadline and time.monotonic()>self.deadline:raise PreOrderCycleError('market_data_deadline')
    def __getattr__(self,name):return getattr(self.client,name)
    def get_stock_bars(self,symbols,timeframe,start,end=None,limit=1000):
        completed=latest_completed_market_date(datetime.now(UTC))
        end=min(end or completed,completed) if completed else end
        result={}
        for symbol in symbols:
            self._check();key=(symbol,timeframe,start,end,limit)
            if key not in self.cache:self.cache[key]=self.client.get_stock_bars([symbol],timeframe,start,end,limit).get(symbol,[])
            result[symbol]=list(self.cache[key])
        # Keep at most a few daily/request windows, with no unbounded process cache.
        if len(self.cache)>1000:self.cache={k:v for k,v in self.cache.items() if k[3]==end}
        return result
    def get_latest_quotes(self,symbols):
        result={}
        for symbol in symbols:self._check();result[symbol]=self.client.get_best_quote(symbol)
        return result
    def get_best_quote(self,symbol):self._check();return self.client.get_best_quote(symbol)
    def cash_price_screen(self, universe, max_price):
        self._check()
        key=(frozenset(universe), max_price)
        cached=self.cash_screen_cache
        if cached is None or cached[0]!=key or time.monotonic()-cached[1]>=300:
            # Bound each child search request by the current cycle deadline.
            self.client.cash_screen_deadline_check=self._check
            try:
                rows=self.client.get_cash_price_universe(universe,max_price)
            except Exception:
                self.cash_universe_report={'method':'cash_first','screen_complete':False,
                    'rows':[],'error':'cash_screen_unavailable_or_incomplete',
                    'evaluated_at':datetime.now(UTC).isoformat()}
                self.save_cash_report()
                raise
            finally:
                self.client.cash_screen_deadline_check=None
            self.cash_screened_at=datetime.now(UTC).isoformat()
            self.cash_screen_cache=(key,time.monotonic(),rows)
        return self.cash_screen_cache[2]
    def _load_cash_progress(self):
        if self.cash_scan_identity is not None:
            return
        self.cash_scan_identity = ""
        if self.cash_report_path is None:
            return
        try:
            report = json.loads(self.cash_report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        progress = report.get("scan_progress") if isinstance(report, dict) else None
        if not isinstance(progress, dict) or not isinstance(progress.get("identity"), str):
            return
        queue, evaluated = progress.get("queue"), progress.get("evaluated")
        if not all(isinstance(items, list) and all(isinstance(s, str) for s in items)
                   for items in (queue, evaluated)):
            return
        self.cash_scan_identity = progress["identity"]
        self.cash_scan_queue = list(dict.fromkeys(queue))
        self.cash_evaluated = set(evaluated)

    def cash_batch(self, identity, ranked_symbols, limit):
        """Rank the initial pass by turnover, then give already waiting names priority."""
        self._load_cash_progress()
        eligible = set(ranked_symbols)
        if self.cash_scan_identity != identity or (eligible and eligible <= self.cash_evaluated):
            self.cash_scan_identity = identity
            self.cash_scan_queue = []
            self.cash_evaluated.clear()
        waiting = [symbol for symbol in self.cash_scan_queue
                   if symbol in eligible and symbol not in self.cash_evaluated]
        known = self.cash_evaluated.union(waiting)
        waiting.extend(symbol for symbol in ranked_symbols if symbol not in known)
        self.cash_scan_queue = waiting
        return waiting[:limit]

    def save_cash_report(self):
        if self.cash_report_path is not None and self.cash_universe_report is not None:
            path=self.cash_report_path
            path.parent.mkdir(parents=True,exist_ok=True)
            temp=path.with_suffix('.tmp')
            self._load_cash_progress()
            report = dict(self.cash_universe_report)
            if self.cash_scan_identity:
                report["scan_progress"] = {"identity": self.cash_scan_identity,
                    "queue": [s for s in self.cash_scan_queue if s not in self.cash_evaluated],
                    "evaluated": sorted(self.cash_evaluated)}
            temp.write_text(json.dumps(report,ensure_ascii=False,allow_nan=False),encoding='utf-8')
            temp.replace(path)
    def get_liquid_overseas_symbols(self,universe,limit=30):
        self._check()
        return self.client.get_liquid_overseas_symbols(universe,limit,
            min_price=self.settings.min_price_usd,max_price=min(self.settings.max_price_usd,self.ceiling))
