from __future__ import annotations
from .etf_core_mode import core_risk_limits, is_core_entry
from .quant_risk.account_tier import low_turnover_buy_order, low_turnover_etf_entry

from dataclasses import asdict, replace

from .ai_quant_lab.audit_logger import AuditEvent, AuditLogger
from .automatic_order_context import automatic_order_context
from .automatic_order_types import AutomaticBlockRequest
from .automatic_risk import CycleReservationLedger
from .broker_response import broker_order_id, broker_response_submitted
from .brokers.common import BrokerRequestError
from .config_manager import ai_features_enabled, record_submitted_order
from .daily_buy_objective import daily_minimum_decision
from .engine_automatic_cycle import EngineAutomaticCycleMixin
from .engine_errors import PreOrderCycleError
from .entry_pricing import price_entry_decision
from .models import AccountSnapshot, Bar, Position, TradeDecision
from .operational_signal_gate import gate_decision, prepare_completed_bars
from .order_decision_diagnostics import decision_risk_costs
from .trading_agents import apply_trading_agents_policy
from .trading_session_store import TradingSessionStore


class EngineCycleMixin(EngineAutomaticCycleMixin):
    def run_once(self) -> list[dict]:
        """Load data, score each symbol, and submit allowed orders."""

        if (
            self.trading_settings is not None
            and self.trading_settings.auto_symbol_selection_enabled
        ):
            return self._run_automatic_symbol_cycle()
        try:
            refresh = getattr(self, "holding_exit_policy", None) is not None
            account = self._load_account(refresh=refresh)
            positions = self._prepare_exit_positions(self._load_positions(refresh=refresh))
        except (BrokerRequestError, OSError) as exc:
            raise PreOrderCycleError("account_state_unavailable") from exc
        base_data_symbols = self._data_symbols()
        data_symbols = [
            *base_data_symbols,
            *(symbol for symbol in positions if symbol not in base_data_symbols),
        ]
        try:
            bars_by_symbol = self._load_recent_bars(data_symbols)
        except (BrokerRequestError, OSError) as exc:
            if getattr(self, "holding_exit_policy", None) is not None:
                return self._run_rule_decision_cycle(
                    {symbol: [] for symbol in positions}, account, positions, symbols=list(positions))
            raise PreOrderCycleError("market_data_unavailable") from exc
        self.trading_session_state.observe_portfolio(positions, self._clock())
        protective_symbols = self._protective_exit_symbols(
            bars_by_symbol,
            positions,
        )
        if protective_symbols:
            return self._run_rule_decision_cycle(
                bars_by_symbol,
                account,
                positions,
                symbols=protective_symbols,
            )
        if self.trading_settings is not None and ai_features_enabled(self.trading_settings):
            ai_result = self._run_ai_decision_cycle(bars_by_symbol, account, positions)
            if ai_result is not None:
                return [ai_result]

        return self._run_rule_decision_cycle(bars_by_symbol, account, positions)

    def _protective_exit_symbols(
        self,
        bars_by_symbol: dict[str, list[Bar]],
        positions: dict[str, Position],
        review: list[dict] | None = None,
    ) -> list[str]:
        if getattr(self, "holding_exit_policy", None) is not None:
            exits = []
            for symbol, position in positions.items():
                bars = bars_by_symbol.get(symbol, [])
                position = self._refresh_expired_exit_position(symbol, position)
                held = self.trading_session_state.position_with_high_water(symbol, position)
                decision = self.strategy.decide(symbol, bars, held)
                decision = self._time_based_sell_decision(symbol, decision, held)
                decision = self._apply_exit_policy(symbol, decision, held, bars)
                quote_error = self._exit_quote_errors.get(symbol) or next(
                    (reason for reason in decision.reasons if reason.startswith("exit_quote_")), None)
                if decision.action == "sell" or quote_error or self._exit_state_error:
                    exits.append(symbol)
                if review is not None:
                    quote = self._exit_quotes.get(symbol)
                    review.append({"symbol": symbol, "action": decision.action, "reasons": list(decision.reasons),
                                   "quote_status": quote_error or "fresh",
                                   "quote_at": quote.timestamp.isoformat() if quote else None})
            return exits
        return [
            symbol
            for symbol, position in positions.items()
            if self.strategy.protective_exit(
                symbol,
                bars_by_symbol.get(symbol, []),
                self.trading_session_state.position_with_high_water(symbol, position),
            )
            is not None
        ]

    def _run_rule_decision_cycle(
        self,
        bars_by_symbol: dict[str, list[Bar]],
        account: AccountSnapshot,
        positions: dict[str, Position],
        symbols: list[str] | None = None,
        entry_symbols: set[str] | None = None,
        automatic_risk_limits=None,
        authorization_purpose: str = "automatic",
        max_daily_order_count: int | None = None,
        daily_minimum_symbol: str = "",
        entry_prices: dict[str, float] | None = None,
    ) -> list[dict]:
        """Run the existing rule-based cycle unchanged."""

        results: list[dict] = []

        reservations = CycleReservationLedger()
        for symbol in self.config.symbols if symbols is None else symbols:
            bars = bars_by_symbol.get(symbol, [])
            position = self._refresh_expired_exit_position(symbol, positions.get(symbol))
            position = reservations.adjusted_position(symbol, position)
            self.trading_session_state.observe_position(symbol, position, self._clock())
            position = self.trading_session_state.position_with_high_water(
                symbol,
                position,
            )
            protective_decision = self.strategy.protective_exit(symbol, bars, position)
            signal_bars = (
                prepare_completed_bars(bars, self.config.timeframe, self._clock())
                if entry_symbols is not None else bars
            )
            decision = protective_decision or self.strategy.decide(symbol, signal_bars, position)
            decision = self._time_based_sell_decision(symbol, decision, position)
            decision = daily_minimum_decision(
                self.strategy, decision, bars, position, due=symbol == daily_minimum_symbol,
            )
            trading_agents_advice = None
            if protective_decision is None:
                trading_agents_advice = self._trading_agents_advice(symbol)
                decision = apply_trading_agents_policy(
                    decision,
                    trading_agents_advice,
                    self.config.trading_agents,
                )
            decision = self._apply_exit_policy(symbol, decision, position, bars)
            if (entry_symbols is not None and protective_decision is None
                    and "max_holding_minutes" not in decision.reasons):
                report = self.last_selection_report
                decision = gate_decision(
                    TradingSessionStore(self.automatic_order_guard.session_store.path.with_name(
                        "completed_decision_session.json")),
                    report.strategy_id if report else "technical_strategy",
                    report.strategy_version if report else "operational-v1",
                    symbol, signal_bars, decision, self._clock(),
                )
            decision = price_entry_decision(
                decision, (entry_prices or {}).get(symbol), self.config.strategy.stop_loss_pct,
                bars=signal_bars, strategy_config=self.config.strategy,
            )
            if (
                entry_symbols is not None
                and symbol not in entry_symbols
                and decision.action == "buy"
            ):
                decision = TradeDecision(
                    symbol,
                    "hold",
                    decision.score,
                    decision.latest_price,
                    [*decision.reasons, "not_selected_for_entry"],
                    decision.risk_per_share,
                )
            order_account, buying_power_check = account, None
            decision = self._prepare_entry_cost_price(decision, signal_bars)
            if decision.action == "buy":
                order_account, buying_power_check = self._account_for_order(
                    account,
                    symbol,
                    decision.latest_price,
                )
            order_account = reservations.adjusted_account(order_account)
            risk_manager = self.risk_manager
            core_entry = is_core_entry(self.config.strategy, symbol, decision) or low_turnover_etf_entry(
                self.config.strategy, symbol, decision
            )
            if core_entry:
                order = low_turnover_buy_order(self.config.strategy, decision, order_account, position)
            else:
                order = risk_manager.build_order(
                    decision,
                    order_account,
                    position,
                    decision.latest_price,
                )
            if order is None and decision.action == "buy":
                decision = replace(decision, action="hold", reasons=[*decision.reasons, "entry_risk_capacity"])
            decision, order = self._etf_core_order_gate(symbol, decision, order, order_account, position)
            cost_reason = self._entry_order_cost_check(decision, signal_bars, order, order_account)
            if cost_reason:
                decision = replace(decision, action="hold", reasons=[*decision.reasons, cost_reason])
                order = None

            response = None
            if order is not None:
                automatic_context = automatic_order_context(
                    self,
                    bars,
                ) if entry_symbols is not None else None
                if automatic_context is not None:
                    automatic_context = replace(
                        automatic_context,
                        authorization_purpose=authorization_purpose,
                        max_daily_order_count=(
                            max_daily_order_count
                            if max_daily_order_count is not None
                            else automatic_context.max_daily_order_count
                        ),
                    )
                response = None
                response = self._settings_block_response(
                    order,
                    order_account,
                    position,
                )
                if response is None and automatic_risk_limits is not None:
                    order, risk_reason = reservations.apply_limits(
                        order,
                        decision,
                        decision.latest_price,
                        account,
                        positions,
                        core_risk_limits(automatic_risk_limits) if core_entry else automatic_risk_limits,
                        self.trading_session_state.buy_count
                        + self.trading_session_state.sell_count,
                        self.trading_session_state.starting_equity,
                        integer_quantity_enabled=self.config.risk.integer_quantity_enabled,
                        estimated_roundtrip_cost_pct=self.config.risk.estimated_roundtrip_cost_pct,
                        estimated_roundtrip_minimum_cost_usd=self.config.risk.estimated_roundtrip_minimum_cost_usd,
                        estimated_sell_tax_pct=self.config.risk.estimated_sell_tax_pct,
                    )
                    if risk_reason:
                        if risk_reason == "learned_daily_loss_limit_reached":
                            self.trading_session_state.daily_loss_breached = True
                        response = {"status": "blocked", "reason": risk_reason}
                if (
                    response is not None
                    and automatic_context is not None
                    and self.config.mode == "live"
                ):
                    self.automatic_order_guard.record_block(
                        AutomaticBlockRequest(
                            automatic_context,
                            order,
                            str(response.get("reason", "settings_guard_blocked")),
                        )
                    )
                if response is None:
                    response = self._submit_or_block_order(
                        order, automatic_context, decision.latest_price,
                        daily_minimum_buy=(symbol == daily_minimum_symbol and order.side == "buy"),
                        risk_per_share=decision.risk_per_share,
                    )
                    record_submitted_order(
                        order,
                        response,
                        self.trading_session_state,
                        self._clock(),
                    )
                    self._etf_core_record(order, response)
                    submitted = broker_response_submitted(response) or (
                        response.get("broker_submitted") is True
                    )
                    if order.side == "buy" and (
                        submitted or self.config.mode == "dry_run"
                    ):
                        reservations.reserve(order, decision.latest_price)

            planned_quantity = (
                order.qty if order.qty is not None else
                (order.notional or 0.0) / decision.latest_price
            ) if order is not None and decision.latest_price > 0 else 0.0
            risk_costs = decision_risk_costs(
                decision, order_account, position, risk_manager.config,
                planned_quantity=planned_quantity,
            )
            if entry_symbols is not None:
                AuditLogger(self.strategy_artifact_paths.audit_log_path).append(AuditEvent(
                    "operational_decision", payload={
                        "symbol": symbol, "action": decision.action,
                        "reasons": list(decision.reasons), "score": decision.score,
                        "evaluation_timestamp": self._clock().isoformat(),
                        "completed_bar_timestamp": signal_bars[-1].timestamp if signal_bars else None,
                        "risk_costs": risk_costs,
                        "exit_diagnostics": asdict(self._decision_exit_diagnostics(symbol, bars, position)),
                        "exit_evidence": getattr(self, "_exit_evidence", {}).get(symbol),
                        "entry_cost_evidence": getattr(self, "_entry_cost_evidence", {}).get(symbol),
                        "order_status": (response or {}).get("status"),
                        "order_reason": (response or {}).get("reason") or "",
                        "order_reason_ko": (response or {}).get("reason_ko") or "",
                        **({"broker_order_id": broker_order_id(response)} if decision.action == "sell"
                           and response and broker_order_id(response) else {}),
                    },
                ))
            results.append(
                {
                    "symbol": symbol,
                    "decision": decision,
                    "order": order,
                    "response": response,
                    "account": order_account,
                    "buying_power_check": buying_power_check,
                    "trading_agents": trading_agents_advice,
                    "exit_diagnostics": self._decision_exit_diagnostics(symbol, bars, position),
                    "exit_evidence": getattr(self, "_exit_evidence", {}).get(symbol),
                    "entry_cost_evidence": getattr(self, "_entry_cost_evidence", {}).get(symbol),
                    "evaluation_timestamp": self._clock().isoformat(),
                    "indicator_timeframe": self.config.timeframe,
                    "risk_costs": risk_costs,
                }
            )
            if isinstance(response, dict) and response.get("terminal") is True:
                break
            if (getattr(self, "one_buy_per_cycle", False) and order is not None
                    and order.side == "buy" and broker_response_submitted(response or {})):
                break
        return results
