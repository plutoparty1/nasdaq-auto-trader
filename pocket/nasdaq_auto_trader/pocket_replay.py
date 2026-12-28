"""Offline composition of the production ranking and technical entry rules.

This is a daily-bar proxy on an explicitly supplied membership snapshot. It does
not fabricate historical quotes, intraday fills, or point-in-time membership.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .account_budget import AccountBudget
from .backtest_execution import ExecutionBook
from .pocket_policy import BudgetRiskManager, POCKET_MAX_OPEN_POSITIONS
from .quant_data.features import PriceBar
from .quant_data.symbol_selector import select_symbols
from .risk import RiskConfig


@dataclass(slots=True)
class CashOnlyReplayBook(ExecutionBook):
    """Recheck modeled opening fills against the same cash and entry caps."""

    entry_risk: RiskConfig | None = field(default=None, kw_only=True)

    def _buy(self, pending, bar, price, impact):
        risk = self.entry_risk
        if risk is None or risk.cash_only_portfolio is not True or risk.max_total_exposure_pct is not None:
            raise ValueError("cash_only_replay_policy_required")
        account = self.account(available=True)
        budget = AccountBudget.from_account(account)
        quantity = self.costs.buy_qty(pending.order, price, budget.spendable_usd)
        if quantity > 0:
            position = self.positions.get(bar.symbol)
            notional = quantity * price
            debit = notional + self.costs.fee(notional)
            if position and not risk.allow_additional_buy:
                return self.reject(pending, bar.timestamp, "position_already_held_at_fill")
            if debit > budget.purchase_cash(risk.min_cash_buffer_pct) + 1e-10:
                return self.reject(pending, bar.timestamp, "cash_reserve_at_fill")
            if debit + (position.market_value if position else 0) > account.equity * risk.max_position_pct + 1e-10:
                return self.reject(pending, bar.timestamp, "single_position_limit_at_fill")
            if risk.max_order_notional is not None and debit > risk.max_order_notional + 1e-10:
                return self.reject(pending, bar.timestamp, "per_order_limit_at_fill")
        # The shared book also checks whole shares, per-trade risk and the
        # fee-inclusive cash debit. Sells still use the ordinary fill path.
        return ExecutionBook._buy(self, pending, bar, price, impact)


class RankedEntrySelector:
    def __init__(self, snapshot, resolution, strategy, risk_config, settings):
        self.snapshot = snapshot
        self.resolution = resolution
        self.strategy = strategy
        self.risk = BudgetRiskManager(risk_config, settings)
        self.shortlist_limit=settings.shortlist_limit
        self.members = {item.symbol for item in snapshot.symbols}
        self.evaluations = 0
        self.selected_cycles = 0

    def __call__(self, histories, positions, account, timestamp):
        self.evaluations += 1
        # Retain the two-slot check only for legacy-policy comparisons.
        # Held-position exits still run independently of the entry shortlist.
        if self.risk.config.cash_only_portfolio is not True and len(positions) >= POCKET_MAX_OPEN_POSITIONS:
            return ()
        # A historical turnover proxy is declared explicitly; today's broker
        # liquidity shortlist cannot prove historical membership or liquidity.
        available = {s: list(items) for s, items in histories.items()
                     if s in self.members and items and items[-1].timestamp == timestamp}
        shortlist = sorted(available, key=lambda s: (
            -available[s][-1].close * available[s][-1].volume, s,
        ))[:self.shortlist_limit]
        strategy_config = getattr(self.strategy, "config", None)
        if strategy_config is not None:
            from nasdaq_auto_trader.quant_risk.pipeline import filter_universe_for_verification
            screen = filter_universe_for_verification(available, strategy_config)
            if screen is not None:
                allowed = set(screen.selected)
                shortlist = [symbol for symbol in screen.selected if symbol in allowed]
        eligible = set()
        prices = {}
        for symbol in shortlist:
            bars = available[symbol]
            position = positions.get(symbol)
            decision = self.strategy.decide(symbol, bars, position)
            if decision.action == 'buy' and self.risk.build_order(
                decision, account, position, decision.latest_price,
            ) is not None:
                eligible.add(symbol)
            prices[symbol] = [PriceBar(b.symbol, b.timestamp, b.open, b.high,
                                      b.low, b.close, b.volume) for b in bars]
        if not eligible:
            return ()
        report = select_symbols(self.snapshot, self.resolution, prices,
                                eligible_symbols=frozenset(eligible), selection_limit=3)
        if report.status == 'blocked':
            raise ValueError('composite_replay_selection_blocked')
        self.selected_cycles += bool(report.selected_symbols)
        return report.selected_symbols
