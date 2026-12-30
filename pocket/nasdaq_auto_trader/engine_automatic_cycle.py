from __future__ import annotations

from dataclasses import replace

from .ai_quant_lab.audit_logger import AuditEvent, AuditLogger
from .automatic_buy_receipts import OrderHistorySource
from .automatic_selection import AutomaticSelectionRequest, EntryEligibilityContext
from .automatic_selection_production import prepare_production_automatic_selection
from .brokers.common import BrokerRequestError
from .daily_buy_objective import daily_buy_due
from .engine_errors import PreOrderCycleError
from .live_authorization import LiveAuthorizationRequest, create_live_authorization
from .buy_candidate_reason import record_session_buy_candidates
from .market_hours import EASTERN, regular_market_session
from .quant_data.symbol_selector import blocked_selection_report_without_snapshot
from .session_state_persistence import save_session_state
from .uncertain_claim_reconcile import reconcile_stale_uncertain_buy_claims


class EngineAutomaticCycleMixin:
    def _run_automatic_symbol_cycle(self) -> list[dict]:
        protection_review = {}
        try:
            return self._execute_automatic_symbol_cycle(protection_review)
        finally:
            if self._persist_automatic_session:
                save_session_state(
                    self.automatic_order_guard.session_store,
                    self.trading_session_state,
                )
            if protection_review:
                # Do not put optional audit I/O in front of a protective sell.
                AuditLogger(self.strategy_artifact_paths.audit_log_path).append(AuditEvent(
                    "held_protection_review", timestamp=protection_review["checked_at"],
                    payload=protection_review,
                ))

    def _execute_automatic_symbol_cycle(self, protection_review) -> list[dict]:
        cycle_reason = ""
        if self.config.mode == "live":
            self._reconcile_uncertain_claims_at_session_start()
            cycle_reason = self.automatic_order_guard.start_cycle(self._clock())
            if cycle_reason and not (
                cycle_reason == "live_authorization_required"
                and self._automatic_session_authorization_allowed()
            ):
                self.last_selection_report = blocked_selection_report_without_snapshot(
                    cycle_reason
                )
                return []
        if self.automatic_preflight_reason:
            self.last_selection_report = blocked_selection_report_without_snapshot(
                self.automatic_preflight_reason
            )
            return []
        try:
            refresh = getattr(self, "holding_exit_policy", None) is not None
            account = self._load_account(refresh=refresh)
            positions = self._prepare_exit_positions(self._load_positions(refresh=refresh))
        except (BrokerRequestError, OSError) as exc:
            raise PreOrderCycleError("account_state_unavailable") from exc
        self.trading_session_state.observe_portfolio(positions, self._clock())
        held_bars = {}
        if positions:
            try:
                held_bars = self._load_recent_bars(list(positions))
            except (BrokerRequestError, OSError) as exc:
                if getattr(self, "holding_exit_policy", None) is None:
                    raise PreOrderCycleError("market_data_unavailable") from exc
                # Fresh quotes still permit the fixed emergency stop. A history
                # outage must not turn off emergency protection for held shares.
                held_bars = {symbol: [] for symbol in positions}
        reviewed_positions = []
        protective_symbols = self._protective_exit_symbols(held_bars, positions, reviewed_positions)
        now = self._clock()
        if reviewed_positions:
            reasons = []
            if any(row["action"] == "sell" for row in reviewed_positions):
                reasons.append("protective_sell_priority")
            if any(row["quote_status"] != "fresh" for row in reviewed_positions):
                reasons.append("held_quote_unavailable")
            if self._exit_state_error:
                reasons.append("holding_exit_state_unavailable")
            protection_review.update(
                schema=1, checked_at=now.isoformat(), account_digest=self._holding_exit_store.account_digest,
                positions=reviewed_positions, entry_screen_deferred=bool(protective_symbols),
                entry_defer_reasons=reasons,
            )
        if protective_symbols:
            from .quant_data.symbol_selector import resolve_strategy, ResolvedStrategy, SelectionReport
            from .quant_data.universe_snapshot import load_default_universe
            resolved = resolve_strategy(self.config.mode, self.strategy_artifact_paths)
            if not isinstance(resolved, ResolvedStrategy):
                self.last_selection_report = blocked_selection_report_without_snapshot(resolved.reason)
                if self.config.mode == 'live':return []
                return self._run_rule_decision_cycle(held_bars,account,positions,
                    symbols=protective_symbols,authorization_purpose='automatic',max_daily_order_count=0)
            if self.config.mode=='live' and self._automatic_session_authorization_allowed():
                reason=self._ensure_automatic_authorization()
                if reason:
                    self.last_selection_report=blocked_selection_report_without_snapshot(reason)
                    return []
            universe = load_default_universe()
            self.last_selection_report = SelectionReport("no_trade", universe.universe_id,
                universe.effective_date.isoformat(), resolved.spec.strategy_id, resolved.spec.version,
                resolved.spec_digest, 0, (), (), warnings=("entry_screen_deferred_for_protection",),
                universe_version=universe.checksum)
            return self._run_rule_decision_cycle(held_bars, account, positions,
                symbols=protective_symbols, entry_symbols=set(), authorization_purpose="automatic", max_daily_order_count=0)
        history = None
        settings = self.trading_settings
        if (
            not protective_symbols and settings is not None
            and settings.daily_minimum_buy_enabled and not settings.dry_run
            and isinstance(self.broker, OrderHistorySource)
        ):
            market_date = now.astimezone(EASTERN).strftime("%Y%m%d")
            try:
                history = self.broker.list_order_history(market_date, market_date)
            except (BrokerRequestError, OSError):
                history = None
        objective = daily_buy_due(settings, self.trading_session_state, now, history)
        try:
            selection = prepare_production_automatic_selection(
                AutomaticSelectionRequest(
                    self.config,
                    self.market_data,
                    self.strategy_artifact_paths,
                    self._clock(),
                    fallback_limit=getattr(self, "selection_fallback_limit", 1),
                    completed_bars_only=getattr(self, "completed_bars_only", False),
                    shortlist_limit=getattr(self,'selection_shortlist_limit',30),
                    entry_context=(
                        None if protective_symbols else EntryEligibilityContext(
                            account, positions, self.trading_settings,
                            self.trading_session_state, self._account_for_order,
                            daily_minimum_due=objective.due,
                            risk_factory=lambda _config: self.risk_manager,
                            cost_checker=self._selection_cost_check if getattr(self, "execution_cost_model", None) is not None else None,
                            market_regime=self._phase1_market_regime,
                        )
                    ),
                )
            )
        except (BrokerRequestError, OSError) as exc:
            raise PreOrderCycleError("market_data_unavailable") from exc
        self.last_selection_report = selection.report
        if settings is not None and settings.daily_minimum_buy_enabled:
            self.last_selection_report = replace(
                selection.report, warnings=(*selection.report.warnings, objective.reason),
            )
        self.automatic_risk_limits = selection.risk_limits
        if selection.daily_loss_breached:
            self.trading_session_state.observe_account(account, self._clock())
            self.trading_session_state.daily_loss_breached = True
        if protective_symbols:
            if (
                self.config.mode == "live"
                and self._automatic_session_authorization_allowed()
            ):
                authorization_reason = self._ensure_automatic_authorization()
                if authorization_reason:
                    self.last_selection_report = blocked_selection_report_without_snapshot(
                        authorization_reason
                    )
                    return []
                cycle_reason = ""
            if cycle_reason:
                self.last_selection_report = blocked_selection_report_without_snapshot(
                    cycle_reason
                )
                return []
            return self._run_rule_decision_cycle(
                held_bars,
                account,
                positions,
                symbols=protective_symbols,
                entry_symbols=set(),
                authorization_purpose="automatic",
                max_daily_order_count=0,
            )
        if selection.report.status == "blocked":
            self._record_buy_candidate_session(selection, ())
            return []
        from .overseas_etp import filter_overseas_etp_buy_candidates
        selected = list(filter_overseas_etp_buy_candidates(
            selection.report.selected_symbols, self.config.strategy,
        ))
        self._record_buy_candidate_session(selection, selected)
        symbols = [*positions, *(symbol for symbol in selected if symbol not in positions)]
        if not symbols:
            return []
        bars_by_symbol = {**held_bars, **selection.bars_by_symbol}
        missing = [symbol for symbol in positions if symbol not in bars_by_symbol]
        if missing:
            try:
                bars_by_symbol.update(self._load_recent_bars(missing))
            except (BrokerRequestError, OSError) as exc:
                raise PreOrderCycleError("market_data_unavailable") from exc
        if (
            self.config.mode == "live"
            and self._automatic_session_authorization_allowed()
        ):
            authorization_reason = self._ensure_automatic_authorization()
            if authorization_reason:
                self.last_selection_report = blocked_selection_report_without_snapshot(
                    authorization_reason
                )
                return []
            cycle_reason = ""
        results = []
        if not cycle_reason:
            results = self._run_rule_decision_cycle(
                bars_by_symbol,
                account,
                positions,
                symbols=symbols,
                entry_symbols=set(selected),
                automatic_risk_limits=selection.risk_limits,
                authorization_purpose="automatic",
                max_daily_order_count=0,
                daily_minimum_symbol=(selected[0] if objective.due and selected else ""),
                entry_prices={symbol: quote[1] for symbol, quote in selection.quotes_by_symbol.items()},
            )
        for item in results:
            item["selection_report"] = self.last_selection_report
        return results

    def _ensure_automatic_authorization(self) -> str:
        return self.automatic_order_guard.ensure_live_authorization(
            create_live_authorization(
                LiveAuthorizationRequest(
                    self.config,
                    self.strategy_artifact_paths,
                    self._clock(),
                    max_attempts=0,
                    purpose="automatic",
                )
            )
        )

    def _session_store_path(self):
        store = getattr(getattr(self, "automatic_order_guard", None), "session_store", None)
        return getattr(store, "path", None)

    def _record_buy_candidate_session(self, selection, selected=None) -> None:
        report = getattr(selection, "report", selection)
        symbols = tuple(selected) if selected is not None else tuple(
            getattr(report, "selected_symbols", ()) or ()
        )
        record_session_buy_candidates(
            self._session_store_path(),
            now=self._clock(),
            selected_symbols=symbols,
            strategy=self.config.strategy,
            report=report,
        )

    def _reconcile_uncertain_claims_at_session_start(self) -> None:
        now = self._clock()
        session = regular_market_session(now)
        day = now.astimezone(EASTERN).date().isoformat()
        marker = f"{day}:{'open' if session.is_open else 'closed'}"
        if getattr(self, "_uncertain_reconcile_marker", "") == marker:
            return
        trigger = "regular_session_start" if session.is_open else "app_start"
        reconcile_stale_uncertain_buy_claims(self, now, trigger=trigger)
        self._uncertain_reconcile_marker = marker

    def _automatic_session_authorization_allowed(self) -> bool:
        settings = self.trading_settings
        return bool(
            settings is not None
            and settings.automatic_session_authorization_enabled
            and settings.unattended_operation_enabled
            and settings.unattended_live_trading_enabled
            and self.config.broker == "kis"
        )
