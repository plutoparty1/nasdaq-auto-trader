"""Entry cost checks before selection, before sizing, and before submission."""
from __future__ import annotations
from .etf_core_mode import is_core_symbol
from .quant_risk.account_tier import is_small_tier_etf, low_turnover_buy_order

from dataclasses import replace

from .brokers.common import BrokerRequestError
from .entry_pricing import price_entry_decision
from .holding_exit_policy import EXIT_POLICY, ExitQuoteError, parse_exit_quote
from .safety_halt_guard import check_pre_submit_buy_price
from .models import TradeDecision


class EngineCostPolicyMixin:
    def _selection_cost_check(self, decision, bars, order, account, quote):
        model = getattr(self, "execution_cost_model", None)
        if model is None:
            return ""
        if quote is None:
            return "entry_cost_quote_unavailable"
        reason, evidence = model.check_entry(decision.symbol, order.qty or 0, decision.latest_price,
            quote[0], quote[1], bars, self.config.strategy, account, self._clock())
        if not hasattr(self, "_entry_cost_evidence"):
            self._entry_cost_evidence = {}
        self._entry_cost_evidence[decision.symbol] = {**evidence, "selection_reason": reason}
        return reason

    def _prepare_entry_cost_price(self, decision, bars):
        if decision.action != "buy" or getattr(self, "execution_cost_model", None) is None:
            return decision
        if not hasattr(self, "_entry_cost_bars"):
            self._entry_cost_bars, self._entry_cost_quotes, self._entry_cost_evidence = {}, {}, {}
        self._entry_cost_bars[decision.symbol] = bars
        try:
            quote = parse_exit_quote(decision.symbol, self.market_data.get_best_quote(decision.symbol),
                                     self._clock(), getattr(self, "holding_exit_policy", EXIT_POLICY))
            self._entry_cost_quotes[decision.symbol] = quote
            if not hasattr(self, "_original_planned_prices"):
                self._original_planned_prices = {}
            self._original_planned_prices[decision.symbol] = float(quote.ask)
            return price_entry_decision(decision, quote.ask, self.config.strategy.stop_loss_pct,
                                        bars=bars, strategy_config=self.config.strategy)
        except (BrokerRequestError, OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ExitQuoteError) else "entry_cost_quote_unavailable"
            return replace(decision, action="hold", reasons=[*decision.reasons, reason])

    def _entry_order_cost_check(self, decision, bars, order, account):
        if order is None or order.side != "buy" or getattr(self, "execution_cost_model", None) is None:
            return ""
        if is_core_symbol(self.config.strategy, order.symbol) or is_small_tier_etf(self.config.strategy, order.symbol):
            return ""
        quote = self._entry_cost_quotes.get(order.symbol)
        if quote is None:
            return "entry_cost_quote_unavailable"
        reason, evidence = self.execution_cost_model.check_entry(order.symbol, order.qty or 0, order.limit_price,
            quote.bid, quote.ask, bars, self.config.strategy, account, self._clock())
        self._entry_cost_evidence[order.symbol] = {**evidence, "initial_reason": reason,
                                                 "quote": self._quote_evidence(quote)}
        return reason

    def _entry_submit_check(self, order):
        if order.side != "buy" or getattr(self, "execution_cost_model", None) is None:
            return order, ""
        try:
            bars = self._entry_cost_bars[order.symbol]
            quote = parse_exit_quote(order.symbol, self.market_data.get_best_quote(order.symbol), self._clock(),
                                     getattr(self, "holding_exit_policy", EXIT_POLICY))
            account = self._load_account(refresh=True)
            account, _ = self._account_for_order(account, order.symbol, quote.ask)
            positions = self._load_positions(refresh=True)
            decision = TradeDecision(order.symbol, "buy", 0, quote.ask, [], quote.ask * self.config.strategy.stop_loss_pct)
            planned = getattr(self, "_original_planned_prices", {}).get(order.symbol, order.limit_price or quote.ask)
            pre_reason = check_pre_submit_buy_price(float(planned), quote.bid, quote.ask)
            if pre_reason:
                return order, pre_reason
            if is_core_symbol(self.config.strategy, order.symbol) or is_small_tier_etf(self.config.strategy, order.symbol):
                allowed = low_turnover_buy_order(self.config.strategy, decision, account, positions.get(order.symbol))
                if allowed is None or (allowed.qty or 0) < (order.qty or 0):
                    return order, "entry_cost_capacity_changed"
                self._entry_cost_quotes[order.symbol] = quote
                return replace(order, type="limit", limit_price=quote.ask), ""
            allowed = self.risk_manager.build_order(decision, account, positions.get(order.symbol), quote.ask)
            if allowed is None or (allowed.qty or 0) < (order.qty or 0):
                return order, "entry_cost_capacity_changed"
            reason, evidence = self.execution_cost_model.check_entry(order.symbol, order.qty or 0, quote.ask,
                quote.bid, quote.ask, bars, self.config.strategy, account, self._clock())
            self._entry_cost_quotes[order.symbol] = quote
            self._entry_cost_evidence[order.symbol].update({"final_cost_check": evidence,
                "final_reason": reason, "final_quote": self._quote_evidence(quote)})
            return replace(order, type="limit", limit_price=quote.ask), reason
        except (BrokerRequestError, OSError, ValueError, KeyError):
            return order, "entry_cost_revalidation_unavailable"

    def _entry_cost_freshness_block(self, order):
        observations = self.execution_cost_model.observations
        if observations is None or not observations.fresh(self._clock()):
            return "entry_settled_fee_evidence_unavailable"
        quote = getattr(self, "_entry_cost_quotes", {}).get(order.symbol)
        if quote is None:
            return "entry_cost_quote_unavailable"
        policy = getattr(self, "holding_exit_policy", EXIT_POLICY)
        age = (self._clock() - quote.timestamp).total_seconds()
        return "entry_cost_quote_stale" if age > policy.quote_max_age_seconds or age < -policy.quote_future_tolerance_seconds else ""
