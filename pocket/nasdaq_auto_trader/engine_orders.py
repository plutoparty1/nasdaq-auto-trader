from __future__ import annotations

from dataclasses import replace

from .automatic_buy_receipts import OrderHistorySource
from .automatic_order_guard import (
    AutomaticOrderBlock,
    AutomaticOrderContext,
)
from .automatic_order_pending import automatic_pending_order_block
from .automatic_sell_receipts import automatic_sell_receipt_block
from .uncertain_claim_reconcile import reconcile_stale_uncertain_buy_claims
from .automatic_order_types import AutomaticBlockRequest
from .broker_response import (
    broker_response_reconcile_required,
    broker_response_status,
    broker_response_submitted,
)
from .broker_failure_policy import is_recoverable_entry_rejection
from .brokers.common import BrokerOrderRejected, BrokerRequestError
from .brokers.kis_diagnostics import public_diagnostics
from .order_block_reasons import korean_block_reason
from .overseas_etp import OVERSEAS_ETP_BUY_EXCLUDED, overseas_etp_buy_blocked
from .order_rejection_guard import OrderRejectionGuard, rejection_guard_path
from .decision_journal import DecisionJournalWriter, make_decision_id
from .safety_halt_guard import SafetyHaltGuard, safety_halt_guard_path
from .config_manager import (
    validate_order_against_settings,
)
from .daily_buy_objective import daily_buy_due
from .engine_types import BrokerResponsePayload, JsonObject
from .market_hours import EASTERN, regular_market_session
from .live_authorization import broker_authorization_digest
from .models import AccountSnapshot, OrderRequest, Position, TradeDecision
from .etf_core_mode import EtfCoreOrderLedger, buy_gate, etf_core_enabled, holds_without_tight_stops, is_core_symbol
from .quant_risk.account_tier import holds_small_tier_etf
from .phase1_guard import time_stop_due
from .production_policy import production_order_block
from .safe_runtime import orders_locked
from .session_claims import AcceptedSellReceipt


def _engine_rejection_guard(engine) -> OrderRejectionGuard:
    store = getattr(getattr(engine, "automatic_order_guard", None), "session_store", None)
    return OrderRejectionGuard(rejection_guard_path(getattr(store, "path", None)))


def _engine_safety_halt_guard(engine) -> SafetyHaltGuard:
    store = getattr(getattr(engine, "automatic_order_guard", None), "session_store", None)
    return SafetyHaltGuard(safety_halt_guard_path(getattr(store, "path", None)))


def _rejected_broker_response(engine, order: OrderRequest, exc: BrokerRequestError) -> JsonObject:
    diagnostics = public_diagnostics(getattr(exc, "diagnostics", {}))
    code = str(getattr(exc, "code", "") or diagnostics.get("msg_cd") or "rejected")
    response = {
        "status": "rejected",
        "msg_cd": code,
        "reason": f"broker_order_rejected:{code}",
        **{key: diagnostics[key] for key in ("rt_cd", "msg1", "exchange") if diagnostics.get(key)},
    }
    if order.side == "buy" and engine.config.mode == "live":
        _engine_rejection_guard(engine).record_buy_rejection(
            order.symbol, engine._clock(), {**diagnostics, "msg_cd": code, "symbol": order.symbol, "side": "buy"},
        )
    return response


def _presubmit_block(
    engine,
    order: OrderRequest,
    reason: str,
    automatic_context: AutomaticOrderContext | None = None,
    *,
    terminal: bool = False,
    already_logged: bool = False,
) -> JsonObject:
    reason = str(reason or "pre_submit_block_reason_missing")
    guard = getattr(engine, "automatic_order_guard", None)
    if (
        not already_logged
        and automatic_context is not None
        and engine.config.mode == "live"
        and guard is not None
    ):
        guard.record_block(AutomaticBlockRequest(automatic_context, order, reason))
    if engine.config.mode == "live":
        now_dt = engine._clock()
        day_str = now_dt.astimezone(EASTERN).date().isoformat()
        sig_ts = str(getattr(automatic_context, "signal_timestamp", "") or now_dt.isoformat())
        _engine_decision_journal(engine).record({
            "decision_id": make_decision_id(day_str, order.symbol, order.side, sig_ts),
            "market_date": day_str,
            "symbol": order.symbol,
            "side": order.side,
            "signal_timestamp": sig_ts,
            "planned_price": order.limit_price,
            "limit_price": order.limit_price,
            "order_outcome": "blocked",
            "outcome_reason": reason,
            "outcome_reason_ko": korean_block_reason(reason),
        })
    payload: JsonObject = {
        "status": "blocked",
        "reason": reason,
        "reason_ko": korean_block_reason(reason),
        "submitted_order": False,
    }
    if terminal:
        payload["terminal"] = True
    return payload


def _engine_decision_journal(engine) -> DecisionJournalWriter:
    store = getattr(getattr(engine, "automatic_order_guard", None), "session_store", None)
    spath = getattr(store, "path", None)
    return DecisionJournalWriter(spath.with_name("decision-journal.jsonl") if spath is not None else None)


class EngineOrderMixin:
    def _submit_or_block_order(
        self,
        order: OrderRequest,
        automatic_context: AutomaticOrderContext | None = None,
        latest_price: float = 0.0,
        *,
        daily_minimum_buy: bool = False,
        risk_per_share: float | None = None,
    ) -> BrokerResponsePayload:
        """Submit an order only when the configured session gate permits it."""

        if orders_locked():
            return _presubmit_block(self, order, "safe_release_order_lock", automatic_context)
        if order.side == "buy" and getattr(self, "execution_cost_model", None) is not None:
            order, cost_reason = self._entry_submit_check(order)
            if cost_reason:
                return _presubmit_block(self, order, cost_reason, automatic_context)
            latest_price = order.limit_price
            risk_per_share = latest_price * self.config.strategy.stop_loss_pct
        if order.side == "sell" and getattr(self, "holding_exit_policy", None) is not None:
            order, exit_reason = self._exit_submit_check(order)
            if exit_reason:
                return _presubmit_block(self, order, exit_reason, automatic_context)
        production_reason = production_order_block(
            self, order, self._clock(),
        )
        if production_reason:
            return _presubmit_block(self, order, production_reason, automatic_context)
        automatic_live = bool(
            self.config.mode == "live"
            and self.trading_settings is not None
            and self.trading_settings.auto_symbol_selection_enabled
        )
        unattended_live_without_strategy = bool(
            self.config.mode == "live"
            and order.side == "buy"
            and self.trading_settings is not None
            and self.trading_settings.unattended_operation_enabled
            and not self.trading_settings.auto_symbol_selection_enabled
        )
        if unattended_live_without_strategy:
            return _presubmit_block(self, 
                order, "unattended_live_requires_approved_strategy", automatic_context, terminal=True,
            )
        if automatic_live and automatic_context is None:
            return _presubmit_block(self, 
                order, "automatic_order_context_missing", automatic_context, terminal=True,
            )
        if self.config.mode == "live":
            if not self.config.allow_live_trading:
                if automatic_context is not None:
                    self.automatic_order_guard.record_block(
                        AutomaticBlockRequest(
                            automatic_context,
                            order,
                            "live_trading_disabled",
                        )
                    )
                return _presubmit_block(self, 
                    order, "live_trading_disabled", automatic_context, already_logged=True,
                )
            if not self.live_order_confirmation:
                if automatic_context is not None:
                    self.automatic_order_guard.record_block(
                        AutomaticBlockRequest(
                            automatic_context,
                            order,
                            "live_order_confirmation_required",
                        )
                    )
                return _presubmit_block(self, 
                    order, "live_order_confirmation_required", automatic_context, already_logged=True,
                )
        if self.config.mode == "dry_run":
            return {
                "status": "dry_run",
                "reason": "dry_run",
                "submitted_order": False,
            }
        if self.config.mode != "dry_run" and self.config.regular_market_hours_only:
            session = regular_market_session(self._clock())
            if not session.is_open:
                if automatic_context is not None and self.config.mode == "live":
                    self.automatic_order_guard.record_block(
                        AutomaticBlockRequest(
                            automatic_context,
                            order,
                            "regular_market_closed",
                        )
                    )
                blocked = _presubmit_block(self, 
                    order, "regular_market_closed", automatic_context, already_logged=True,
                )
                blocked["session"] = session.to_dict()
                return blocked
        permit = None
        if automatic_context is not None and self.config.mode == "live":
            # A waiting receipt is not a new attempt. Check again under the
            # ordinary reservation to cover another worker acting in between.
            # A stale uncertain buy claim blocks every automatic order. Clear it
            # first, but only when broker evidence shows no buy reached KIS.
            reconcile_stale_uncertain_buy_claims(self)
            prior_sell = automatic_sell_receipt_block(self, order)
            if prior_sell is not None:
                self.automatic_order_guard.record_block(AutomaticBlockRequest(
                    automatic_context, order, prior_sell.reason, terminal=prior_sell.terminal))
                return {"status": "blocked", "reason": prior_sell.reason, "terminal": prior_sell.terminal}
            permit = self.automatic_order_guard.begin(
                automatic_context,
                order,
                self._clock(),
            )
            if isinstance(permit, AutomaticOrderBlock):
                return {
                    "status": "blocked",
                    "reason": permit.reason,
                    "terminal": permit.terminal,
                }
            pending_block = automatic_pending_order_block(
                self, order, latest_price, risk_per_share=risk_per_share,
            )
            if isinstance(pending_block, AutomaticOrderBlock):
                outcome_block = self.automatic_order_guard.finish(
                    permit, {"status": "blocked", "reason": pending_block.reason},
                )
                block = outcome_block or pending_block
                return _presubmit_block(self, 
                    order, block.reason, automatic_context, terminal=block.terminal, already_logged=True,
                )
            permit = replace(permit, initial_position_qty=pending_block.initial_position_qty,
                             account_digest=broker_authorization_digest(self.config))
        if daily_minimum_buy:
            now = self._clock()
            history = None
            if isinstance(self.broker, OrderHistorySource):
                market_date = now.astimezone(EASTERN).strftime("%Y%m%d")
                try:
                    history = self.broker.list_order_history(market_date, market_date)
                except (BrokerRequestError, OSError):
                    history = None
            objective = daily_buy_due(
                self.trading_settings, self.trading_session_state, self._clock(), history,
            )
            reason = "" if objective.due else (
                "daily_minimum_objective_changed"
                if objective.reason == "daily_minimum_buy_filled" else objective.reason
            )
            if (order.side != "buy" or order.qty != 1 or order.notional is not None
                or self.trading_settings is None or self.trading_settings.dry_run):
                reason = "daily_minimum_settings_invalid"
            if (self.config.regular_market_hours_only
                and not regular_market_session(self._clock()).is_open):
                reason = "regular_market_closed"
            if reason:
                block = AutomaticOrderBlock(reason)
                if permit is not None:
                    outcome_block = self.automatic_order_guard.finish(
                        permit, {"status": "blocked", "reason": reason},
                    )
                    block = outcome_block or block
                return _presubmit_block(self, 
                    order, block.reason, automatic_context, terminal=block.terminal, already_logged=True,
                )
        if permit is not None:
            final_block = self.automatic_order_guard.confirm(permit, order, self._clock())
            if final_block is not None:
                return _presubmit_block(self, 
                    order, final_block.reason, automatic_context,
                    terminal=final_block.terminal, already_logged=True,
                )
        production_reason = production_order_block(
            self, order, self._clock(), final=True,
        )
        if production_reason:
            if permit is not None:
                self.automatic_order_guard.finish(
                    permit, {"status": "blocked", "reason": production_reason},
                )
            return _presubmit_block(self, 
                order, production_reason, automatic_context, already_logged=permit is not None,
            )
        exit_reason = self._exit_freshness_block(order) if (
            order.side == "sell" and getattr(self, "holding_exit_policy", None) is not None) else ""
        if exit_reason:
            if permit is not None:
                self.automatic_order_guard.finish(permit, {"status": "blocked", "reason": exit_reason})
            return _presubmit_block(self, 
                order, exit_reason, automatic_context, already_logged=permit is not None,
            )
        if order.side == "buy" and getattr(self, "execution_cost_model", None) is not None:
            cost_reason = self._entry_cost_freshness_block(order)
            if cost_reason:
                if permit is not None:
                    self.automatic_order_guard.finish(permit, {"status": "blocked", "reason": cost_reason})
                return _presubmit_block(self, 
                    order, cost_reason, automatic_context, already_logged=permit is not None,
                )
        if order.side == "buy" and self.config.mode == "live":
            halt_reason = _engine_safety_halt_guard(self).order_block_reason("buy", order.symbol, self._clock())
            if halt_reason:
                if permit is not None:
                    self.automatic_order_guard.finish(permit, {"status": "blocked", "reason": halt_reason})
                return _presubmit_block(self, 
                    order, halt_reason, automatic_context, already_logged=permit is not None,
                )
            rejection_reason = _engine_rejection_guard(self).buy_block_reason(order.symbol, self._clock())
            if rejection_reason:
                if permit is not None:
                    self.automatic_order_guard.finish(permit, {"status": "blocked", "reason": rejection_reason})
                return _presubmit_block(self, 
                    order, rejection_reason, automatic_context, already_logged=permit is not None,
                )
            if overseas_etp_buy_blocked(self.config.strategy, order.symbol):
                if permit is not None:
                    self.automatic_order_guard.finish(
                        permit, {"status": "blocked", "reason": OVERSEAS_ETP_BUY_EXCLUDED},
                    )
                return _presubmit_block(self, 
                    order, OVERSEAS_ETP_BUY_EXCLUDED, automatic_context, already_logged=permit is not None,
                )
        if permit is not None and order.side == "sell":
            self.automatic_order_guard.session_store.prepare_sell_submission(permit.key, AcceptedSellReceipt(
                "", order.symbol, permit.key.market_date, permit.initial_position_qty,
                permit.planned_quantity, permit.account_digest))
        if order.side == "buy" and self.config.mode == "live":
            _engine_safety_halt_guard(self).record_buy_attempt(self._clock())
        try:
            response = self.broker.submit_order(order)
        except BrokerOrderRejected as exc:
            response = _rejected_broker_response(self, order, exc)
        except (BrokerRequestError, OSError) as exc:
            if (
                isinstance(exc, BrokerRequestError)
                and order.side == "buy"
                and is_recoverable_entry_rejection(exc)
            ):
                response = _rejected_broker_response(self, order, exc)
            elif permit is None or order.side != "sell":
                raise
            else:
                response = {"status": "unknown"}
        else:
            if order.side == "buy" and self.config.mode == "live" and broker_response_submitted(response):
                _engine_rejection_guard(self).record_buy_success(self._clock())
            if self.config.mode == "live" and isinstance(response, dict):
                fill_px = response.get("average_fill_price") or response.get("filled_avg_price") or response.get("fill_price")
                planned_px = getattr(self, "_original_planned_prices", {}).get(order.symbol) or order.limit_price
                if fill_px is not None and planned_px:
                    try:
                        _engine_safety_halt_guard(self).record_fill_deviation(
                            order.symbol, order.side, float(planned_px), float(fill_px),
                            self._clock(), limit_price=order.limit_price, broker=self.broker,
                        )
                    except (TypeError, ValueError):
                        pass
        if permit is not None:
            outcome_block = self.automatic_order_guard.finish(permit, response)
            if outcome_block is not None:
                blocked = _presubmit_block(self, 
                    order, outcome_block.reason, automatic_context,
                    terminal=outcome_block.terminal, already_logged=True,
                )
                blocked["broker_submitted"] = broker_response_submitted(response)
                return blocked
        if self.config.mode == "live":
            now_dt = self._clock()
            day_str = now_dt.astimezone(EASTERN).date().isoformat()
            sig_ts = str(getattr(automatic_context, "signal_timestamp", "") or now_dt.isoformat())
            planned_px = getattr(self, "_original_planned_prices", {}).get(order.symbol) or order.limit_price
            fill_px = response.get("average_fill_price") or response.get("filled_avg_price") or response.get("fill_price") if isinstance(response, dict) else None
            _engine_decision_journal(self).record({
                "decision_id": make_decision_id(day_str, order.symbol, order.side, sig_ts),
                "market_date": day_str,
                "symbol": order.symbol,
                "side": order.side,
                "signal_timestamp": sig_ts,
                "planned_price": planned_px,
                "limit_price": order.limit_price,
                "fill_price": fill_px,
                "order_outcome": "submitted" if broker_response_submitted(response) else str(response.get("status") if isinstance(response, dict) else "unknown"),
                "outcome_reason": str(response.get("reason", "") if isinstance(response, dict) else ""),
                "outcome_reason_ko": korean_block_reason(str(response.get("reason", "") if isinstance(response, dict) else "")),
            })
        if self.config.mode == "dry_run" or broker_response_submitted(response):
            return response
        response_status = broker_response_status(response)
        if broker_response_reconcile_required(response):
            return {
                "status": "blocked",
                "reason": "order_response_reconcile_required",
                "terminal": True,
                "broker_response": response,
            }
        return {
            "status": "blocked",
            "reason": f"order_response_not_submitted:{response_status}",
            "reason_ko": korean_block_reason(f"order_response_not_submitted:{response_status}"),
            "broker_response": response,
        }

    def _settings_block_response(
        self,
        order: OrderRequest,
        account: AccountSnapshot,
        position: Position | None,
    ) -> JsonObject | None:
        """Apply GUI settings as a final pre-submit safety gate."""

        if self.trading_settings is None:
            return None
        return validate_order_against_settings(
            order,
            account,
            position,
            self.trading_settings,
            self.trading_session_state,
            self._clock(),
            self.config.mode,
        )

    def _time_based_sell_decision(
        self,
        symbol: str,
        decision: TradeDecision,
        position: Position | None,
    ) -> TradeDecision:
        """Turn a hold decision into sell when the GUI session hold timer expires."""

        settings = self.trading_settings
        if holds_without_tight_stops(self.config.strategy, symbol) or holds_small_tier_etf(self.config.strategy, symbol):
            return decision
        if (
            settings is not None and position is not None and position.qty > 0
            and decision.action != "sell"
            and time_stop_due(self.config.strategy, self.trading_session_state.held_minutes(symbol, self._clock()))
        ):
            return TradeDecision(
                symbol, "sell", max(decision.score, 91), decision.latest_price,
                [*decision.reasons, "phase1_time_stop"], decision.risk_per_share,
            )
        if (
            settings is None
            or not settings.time_based_sell_enabled
            or position is None
            or position.qty <= 0
            or decision.action == "sell"
        ):
            return decision
        held_minutes = self.trading_session_state.held_minutes(symbol, self._clock())
        if held_minutes is None or held_minutes < settings.max_holding_minutes:
            return decision
        return TradeDecision(
            symbol,
            "sell",
            max(decision.score, 91),
            decision.latest_price,
            [*decision.reasons, "max_holding_minutes"],
            decision.risk_per_share,
        )

    def _etf_core_ledger(self) -> EtfCoreOrderLedger:
        ledger = getattr(self, "_etf_core_order_ledger", None)
        if ledger is None:
            store = getattr(getattr(self, "automatic_order_guard", None), "session_store", None)
            path = getattr(store, "path", None)
            ledger = EtfCoreOrderLedger(path.with_name("etf_core_order_ledger.json") if path is not None else None)
            self._etf_core_order_ledger = ledger
        return ledger

    def _etf_core_order_gate(
        self,
        symbol: str,
        decision: TradeDecision,
        order: OrderRequest | None,
        account: AccountSnapshot,
        position: Position | None,
    ) -> tuple[TradeDecision, OrderRequest | None]:
        """ETF core whitelist, whole-share cash+fee and monthly turnover gate (buys only)."""

        strategy = self.config.strategy
        if order is None or order.side != "buy" or not etf_core_enabled(strategy):
            return decision, order
        gated, reason = buy_gate(
            strategy, symbol, order, decision.latest_price,
            min(account.cash, account.buying_power), position,
            self._etf_core_ledger().count(self._clock()),
            self._etf_core_ledger().days_since_sell(self._clock()),
        )
        if reason:
            return replace(decision, action="hold", reasons=[*decision.reasons, reason]), None
        return decision, gated

    def _etf_core_record(self, order: OrderRequest | None, response: BrokerResponsePayload | None) -> None:
        if order is None or response is None or not is_core_symbol(self.config.strategy, order.symbol):
            return
        if broker_response_submitted(response) or response.get("broker_submitted") is True \
                or response.get("status") == "dry_run":
            self._etf_core_ledger().record(self._clock(), order.side)
