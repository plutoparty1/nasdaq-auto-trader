"""Fresh held-position prices and observation gating for production exits."""
from __future__ import annotations

from dataclasses import asdict, replace
from math import isclose

from .brokers.common import BrokerRequestError
from .exit_diagnostics import exit_diagnostics
from .holding_exit_policy import ExitQuoteError, parse_exit_quote
from .holding_exit_store import HoldingExitStore
from .live_authorization import broker_authorization_digest
from .models import TradeDecision
from .net_execution_costs import PROFIT_REASONS


class EngineExitPolicyMixin:
    def _prepare_exit_positions(self, positions):
        policy = getattr(self, "holding_exit_policy", None)
        if policy is None:
            return positions
        self._exit_quotes, self._exit_quote_errors, self._exit_evidence = {}, {}, {}
        self._exit_bars, self._exit_positions = {}, {}
        self._exit_quote_rereads = set()
        self._exit_state_error = ""
        self._holding_exit_store = HoldingExitStore(
            self.automatic_order_guard.session_store.path.with_name("holding_exit_state.json"),
            broker_authorization_digest(self.config))
        try:
            receipts = getattr(self.automatic_order_guard.session_store, "managed_receipts", lambda: ())()
            entry_dates = {}
            for receipt in receipts:
                entry_dates[receipt.symbol] = max(entry_dates.get(receipt.symbol, ""), receipt.market_date)
            self._holding_exit_store.reconcile(positions, self._clock(), entry_dates)
        except (OSError, ValueError, RuntimeError):
            self._exit_state_error = "holding_exit_state_unavailable"
        self._exit_positions = {s: self._read_exit_mark(s, pos) for s, pos in positions.items()}
        return self._exit_positions

    def _read_exit_mark(self, symbol, position):
        try:
            quote = parse_exit_quote(symbol, self.market_data.get_best_quote(symbol),
                                     self._clock(), self.holding_exit_policy)
        except (BrokerRequestError, OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ExitQuoteError) else "exit_quote_unavailable"
            return self._invalid_exit_mark(symbol, position, reason)
        self._exit_quotes[symbol] = quote
        self._exit_evidence[symbol] = {"quote": self._quote_evidence(quote)}
        return replace(position, market_value=quote.bid * position.qty)

    def _invalid_exit_mark(self, symbol, position, reason):
        self._exit_quotes.pop(symbol, None)
        self._exit_quote_errors[symbol] = reason
        self._exit_evidence[symbol] = {"quote_error": reason}
        return replace(position, market_value=0)

    def _refresh_expired_exit_position(self, symbol, position):
        """Reprice once only if this cycle accepted a quote that has since aged out."""
        if position is None or getattr(self, "holding_exit_policy", None) is None:
            return position
        quote = self._exit_quotes.get(symbol)
        if quote is None or (self._clock() - quote.timestamp).total_seconds() <= self.holding_exit_policy.quote_max_age_seconds:
            return position
        if symbol in self._exit_quote_rereads:
            marked = self._invalid_exit_mark(symbol, position, "exit_quote_stale")
        else:
            self._exit_quote_rereads.add(symbol)
            marked = self._read_exit_mark(symbol, position)
        self._exit_evidence[symbol]["expired_quote_timestamp"] = quote.timestamp.isoformat()
        self._exit_positions[symbol] = marked
        return marked

    @staticmethod
    def _quote_evidence(quote):
        row = asdict(quote)
        row["timestamp"] = quote.timestamp.isoformat()
        row["received_at"] = quote.received_at.isoformat()
        return row

    def _apply_exit_policy(self, symbol, decision, position, bars):
        if getattr(self, "holding_exit_policy", None) is None or position is None:
            return decision
        self._exit_bars[symbol] = bars
        reason = self._exit_quote_errors.get(symbol, "")
        if not reason:
            quote = self._exit_quotes.get(symbol)
            if quote is None:
                reason = "exit_quote_unavailable"
            elif (self._clock() - quote.timestamp).total_seconds() > self.holding_exit_policy.quote_max_age_seconds:
                reason = "exit_quote_stale"
            else:
                decision = replace(decision, latest_price=quote.bid)
        if reason:
            return TradeDecision(symbol, "hold", 0, 0, [reason])
        model = getattr(self, "execution_cost_model", None)
        if model is not None and decision.action == "sell" and PROFIT_REASONS.intersection(decision.reasons):
            entry_date = None
            try:
                entry_date = self._holding_exit_store.entry_date(symbol)
            except (OSError, ValueError, RuntimeError):
                pass
            try:
                estimated = model.estimate(symbol, position.qty, position.avg_entry_price,
                    quote.bid, quote.bid, quote.ask, entry_date=entry_date)
                self._exit_evidence.setdefault(symbol, {})["profit_cost_check"] = estimated.evidence()
                # Profit confirmation is independent of decline observation.
                # Clearing prior decline evidence is best effort; corrupt
                # observation state does not force a profitable position to wait.
                try:
                    self._holding_exit_store.apply(replace(decision, action="hold"), self._clock(),
                                                   self.holding_exit_policy.normal_confirmation_sessions)
                except (OSError, ValueError, RuntimeError):
                    pass
                if estimated.net_profit > 0:
                    self._exit_evidence[symbol]["observation"] = {"classification": "net_profit_exit",
                        "reason": "profit_exit_no_observation_wait", "confirmations_required": 0}
                    return decision
                return replace(decision, action="hold", reasons=[*decision.reasons, "profit_after_cost_nonpositive"])
            except (ValueError, ArithmeticError):
                return replace(decision, action="hold", reasons=[*decision.reasons, "profit_cost_check_unavailable"])
        try:
            if self._exit_state_error and "fixed_stop_loss" not in decision.reasons:
                raise ValueError(self._exit_state_error)
            decision, observation = self._holding_exit_store.apply(
                decision, self._clock(), self.holding_exit_policy.normal_confirmation_sessions)
            self._exit_evidence.setdefault(symbol, {})["observation"] = observation
            return decision
        except (OSError, ValueError, RuntimeError):
            return TradeDecision(symbol, "hold", 0, decision.latest_price, ["holding_exit_state_unavailable"])

    def _exit_submit_check(self, order):
        """Re-read before authorization binds the final order; never authorize it here."""
        if order.side != "sell" or getattr(self, "holding_exit_policy", None) is None:
            return order, ""
        try:
            prior = self._exit_positions[order.symbol]
            positions = self._load_positions(refresh=True)
            current = positions.get(order.symbol)
            if current is None or not isclose(current.qty, prior.qty) or not isclose(current.avg_entry_price, prior.avg_entry_price):
                return order, "exit_position_changed"
            quote = parse_exit_quote(order.symbol, self.market_data.get_best_quote(order.symbol),
                                     self._clock(), self.holding_exit_policy)
            current = replace(current, market_value=current.qty * quote.bid)
            current = self.trading_session_state.position_with_high_water(order.symbol, current)
            bars = self._exit_bars[order.symbol]
            decision = self.strategy.decide(order.symbol, bars, current)
            decision = self._time_based_sell_decision(order.symbol, decision, current)
            self._exit_quotes[order.symbol] = quote
            self._exit_evidence[order.symbol]["final_quote"] = self._quote_evidence(quote)
            decision = self._apply_exit_policy(order.symbol, decision, current, bars)
            if decision.action != "sell":
                return order, "exit_signal_changed"
            self._exit_positions[order.symbol] = current
            # Exit pricing is marketable at the current best bid. Subsequent
            # serializer/ownership/authorization gates remain in force.
            final_order = replace(order, type="limit", limit_price=quote.bid)
            self._exit_evidence[order.symbol]["final_order"] = asdict(final_order)
            return final_order, ""
        except (BrokerRequestError, OSError, KeyError, ValueError, RuntimeError) as exc:
            return order, str(exc) if isinstance(exc, ExitQuoteError) else "exit_revalidation_unavailable"

    def _exit_freshness_block(self, order):
        if order.side != "sell" or getattr(self, "holding_exit_policy", None) is None:
            return ""
        quote = self._exit_quotes.get(order.symbol)
        if quote is None:
            return "exit_quote_unavailable"
        age = (self._clock() - quote.timestamp).total_seconds()
        if age > self.holding_exit_policy.quote_max_age_seconds:
            return "exit_quote_stale"
        if age < -self.holding_exit_policy.quote_future_tolerance_seconds:
            return "exit_quote_future"
        return ""

    def _decision_exit_diagnostics(self, symbol, bars, position):
        details = exit_diagnostics(self.strategy, bars, position)
        if getattr(self, "holding_exit_policy", None) is not None:
            quote = self._exit_quotes.get(symbol)
            if quote is not None:
                details = replace(details, price_source=quote.source,
                                  price_timestamp=quote.timestamp.isoformat(), decision_price=quote.bid)
            elif position is not None:
                details = replace(details, price_source="unavailable", price_timestamp=None, decision_price=None)
        return details
