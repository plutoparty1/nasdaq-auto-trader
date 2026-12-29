"""Live-only web service. All financial actions retain existing production gates."""
from __future__ import annotations

import csv
import io
import json
import math
import threading
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .performance_insights import comparison_document, performance_document
from .pocket_policy import BudgetRiskManager, PocketSettings, cents
from .pocket_store import PocketStore
from .broker_response import broker_response_submitted
from .brokers.common import BrokerRequestError
from .redaction import redact_text

BLOCKERS = {
    "automatic_sell_receipt_reconciliation_pending": "이 종목의 매도 주문 상태와 남은 보유 수량을 증권사 기록과 대조하고 있습니다.",
    "automatic_buy_receipt_reconciliation_pending": "이 종목의 매수 주문 상태와 보유 수량을 증권사 기록과 대조하고 있습니다.",
    "automatic_order_reconciliation_unavailable": "주문 내역을 대조할 자료를 확인하지 못해 주문을 보류했습니다.",
    "claim_finalization_failed_reconcile_required": "주문 접수 결과를 장부에 확정하지 못해 증권사 기록을 다시 확인합니다.",
    "universe_refresh_required": "공식 나스닥 종목 목록을 수집하고 있습니다. 자동으로 다시 확인합니다.",
    "universe_snapshot_stale": "공식 종목 목록이 오래되어 갱신을 기다립니다.",
    "budget_cannot_afford_minimum_share": "현재 예산과 투자 한도로 허용 가격의 1주를 살 수 없습니다. 적용 한도를 확인해 주세요.",
    "pocket_period_expired": "30일 운용 기간이 끝났습니다. 새 기간의 조건을 검토해 주세요.",
    "outside_regular_session": "미국 정규장에 다시 켜 주세요.",
    "actual_fee_review_required": "실제 계좌 수수료를 확인해 주세요.",
    "valid_account_fee_schedule_required": "수수료 수치·출처·적용 기간을 확인해 주세요.",
    "production_approval_required": "실거래가 꺼져 있습니다.",
    "production_approval_expired": "당일 승인이 끝나 실거래가 꺼졌습니다.",
    "strategy_live_not_approved": "기존 전략의 실거래 검증이 필요합니다.",
    "other_trader_process_present": "다른 거래 프로그램이 실행 중입니다.",
    "kis_readonly_account_unavailable": "계좌를 불러오지 못했습니다.",
    "account_funding_required": "주문 가능한 잔액이 없습니다.",
    "existing_positions_require_separate_management_review": "기존 보유분을 먼저 확인해야 합니다.",
    "existing_open_orders_require_reconciliation": "미체결 주문을 먼저 확인해야 합니다.",
    "preflight_review_changed": "계좌·설정이 바뀌었습니다. 다시 켜 주세요.",
    "pocket_loss_or_period_limit": "계좌 손실 한도 차단 기록이 있습니다. 평가·결제 내역과 차단 근거를 확인해 주세요.",
    "pocket_daily_attempt_limit": "오늘 설정한 신규 매수 시도 한도를 모두 사용했습니다.",
    "pocket_budget_exceeded": "실제 계좌 현금 예산·주문 가능 금액 또는 투자 한도를 넘습니다.",
    "pocket_pending_orders": "미체결 주문 확인이 끝날 때까지 기다립니다.",
    "pocket_price_or_quantity": "5~20달러, 정수 수량 조건을 충족하지 않습니다.",
    "pocket_fee_required": "실제 수수료 자료가 필요합니다.",
    "pocket_account_unavailable": "새로운 잔고 조회에 실패해 주문을 보류합니다.",
    "pocket_attempt_store_unavailable": "매수 횟수 기록을 확인할 수 없어 주문을 보류합니다.",
}

DECISION_REASONS = {
    **BLOCKERS,
    "entry_net_profit_nonpositive": "목표 이익에서 예상 거래비용을 빼면 남는 금액이 없어 매수를 보류합니다.",
    "entry_settled_fee_evidence_unavailable": "실제 결제 수수료 자료가 없거나 오래되어 신규 매수를 보류합니다.",
    "entry_cost_risk_capacity": "상세 거래비용을 포함한 예상 손실이 기존 위험 예산을 넘습니다.",
    "entry_cost_quote_unavailable": "매수 비용 계산에 필요한 최신 호가를 받지 못했습니다.",
    "entry_cost_quote_stale": "주문 직전 매수 호가가 오래되어 재조회합니다.",
    "entry_cost_capacity_changed": "주문 직전 가격·매수 여력이 바뀌어 매수를 보류합니다.",
    "entry_cost_revalidation_unavailable": "주문 직전 비용·가격·잔액을 확인하지 못했습니다.",
    "profit_after_cost_nonpositive": "익절 신호가 있지만 비용 차감 후 이익이 남지 않아 관찰합니다.",
    "profit_cost_check_unavailable": "익절의 비용 차감 이익을 확인하지 못해 재조회합니다.",
    "entry_day_observation": "매수 당일은 긴급 손절 외에 매도하지 않고 관찰합니다.",
    "normal_exit_confirmation_pending": "일반 매도 신호가 다음 거래일에도 이어지는지 확인합니다.",
    "holding_exit_state_unavailable": "보유 관찰 기록을 확인할 수 없어 일반 매도를 보류합니다.",
    "exit_quote_stale": "매도 호가가 오래되어 새 시세를 기다립니다.",
    "exit_quote_unavailable": "최신 매도 호가를 받지 못해 재조회합니다.",
    "exit_quote_timestamp_missing": "호가 시각을 확인할 수 없어 매도를 보류합니다.",
    "exit_quote_timestamp_invalid": "호가 시각이 잘못되어 매도를 보류합니다.",
    "exit_quote_future": "호가 시각과 현재 시각이 맞지 않아 재조회합니다.",
    "exit_quote_spread_too_wide": "매수·매도 호가 차이가 커서 가격을 다시 확인합니다.",
    "exit_signal_changed": "주문 직전 재확인에서 매도 조건이 해소되어 보류합니다.",
    "exit_position_changed": "주문 직전 보유 수량·평균가가 바뀌어 다시 확인합니다.",
    "exit_revalidation_unavailable": "주문 직전 가격·보유 상태를 확인하지 못했습니다.",
    "entry_risk_capacity": "1주 비용이 예산 또는 손실 한도를 넘습니다.",
    "completed_bar_already_evaluated": "같은 가격 구간은 다시 매매하지 않고 기다립니다.",
    "conflicting_entry_exit_signal": "매수·매도 신호가 겹쳐 기다립니다.",
    "no_completed_bar": "마감된 가격 자료가 부족해 기다립니다.",
    "no_data": "가격 자료를 받지 못했습니다.",
    "not_enough_data": "판단에 필요한 가격 기록이 부족합니다.",
    "not_selected_for_entry": "더 높은 순위의 후보를 우선 확인합니다.",
    "fixed_stop_loss": "설정한 손절 기준에 도달했습니다.",
    "atr_stop_loss": "가격 변동을 반영한 손절 기준에 도달했습니다.",
    "fixed_take_profit": "설정한 이익 실현 기준에 도달했습니다.",
    "atr_take_profit": "가격 변동을 반영한 이익 실현 기준에 도달했습니다.",
    "max_daily_buy_count_reached": "오늘의 매수 횟수 한도에 도달했습니다.",
    "production_start_required": "실거래가 꺼져 있어 주문하지 않았습니다.",
}


def decision_view(result):
    decision = result.get("decision")
    response = result.get("response") or {}
    action = getattr(decision, "action", result.get("action", "hold"))
    reasons = [str(response["reason"])] if response.get("reason") else list(getattr(decision, "reasons", []))
    status = "submitted" if broker_response_submitted(response) else "blocked" if response.get("status") in ("blocked", "rejected") else "signal"
    explanation = next((DECISION_REASONS[reason] for reason in reversed(reasons) if reason in DECISION_REASONS), "")
    if not explanation:
        explanation = ("주문을 접수했습니다. 체결 여부는 매매 기록에서 확인하세요." if status == "submitted" else
                       "주문 조건을 충족하지 않아 보류했습니다." if status == "blocked" else
                       "승인 전략의 매수 조건을 충족했습니다." if action == "buy" else
                       "승인 전략의 매도 조건을 충족했습니다." if action == "sell" else "매매 조건이 갖춰지기를 기다립니다.")
    return {"symbol": str(result.get("symbol", "")), "action": action, "status": status,
            "reason": redact_text(", ".join(reasons)), "explanation": explanation,
            "exit_evidence": result.get("exit_evidence"),
            "entry_cost_evidence": result.get("entry_cost_evidence")}


class LiveWebService:
    def __init__(self, state_dir: Path, app_dir: Path | None = None, original_data: Path | None = None):
        self.launch_state_dir = Path(state_dir)
        self.store = PocketStore(state_dir)
        self.lock = threading.RLock()
        self.service = None
        self.schedule = None
        self.stop_requested = threading.Event()
        self.review = {}
        self.account_id = ""
        self.account = None
        self.positions = []
        self.trades = []
        self.trade_history_checked_at = ""
        self.trade_history_stale = True
        self.open_orders = []
        self.error = ""
        self.last_broker_rejection = {}
        self.last_scan = ""
        self.last_block = ""
        self.cached_status = {}
        from .pocket_health import HealthLog
        self.health = HealthLog(state_dir / "operational-errors.jsonl")
        self.research = None
        self.cashflow_import = None
        self.account_valuation = {}
        if app_dir and original_data:
            from .production_runtime import load_runtime, isolate_runtime
            from .production_service import ProductionService
            from .live_authorization import broker_authorization_digest
            runtime = load_runtime(app_dir, original_data)
            isolate_runtime(runtime)
            # Risk counters follow the operating account, never an optional launch directory.
            self.store = PocketStore(runtime.state_root / "pocket_web")
            policy_path = app_dir / "pocket-policy.json"
            if not policy_path.exists():
                self._write_policy(policy_path, self.store.settings())
            # The production folder owns the reviewed policy across alternate state-dir launches.
            prior_goal=self.store.settings().goal_krw
            policy_values=json.loads(policy_path.read_text(encoding="utf-8"))
            policy_values['goal_krw']=prior_goal
            self.store.save_settings(PocketSettings.parse(policy_values))
            self.service = ProductionService(runtime)
            self.account_id = broker_authorization_digest(runtime.config)
            self.service.factory.risk_adapter = lambda risk: BudgetRiskManager(risk, self.settings())
            self.service.factory.pocket_settings = self.settings
            self.health = HealthLog(runtime.state_root / "pocket_web" / "operational-errors.jsonl")
            from .pocket_jobs import BackgroundJobs
            self.research = BackgroundJobs(self)
            self._original_order_check = self.service.gate.order_checker
            self.service.gate.order_checker = self._order_check
            self.service.gate.submission_checker = self._reserve_attempt
            from .pocket_schedule import RecurringOperation
            self.schedule = RecurringOperation(runtime.state_root / "pocket_web" / "recurring-consent.json", self.service)
            saved_consent = self.schedule.read()
            self.store.period_id = saved_consent.get("period_id") or saved_consent.get("consent_id")
            if not self.store.period_id:
                now=datetime.now(UTC)
                prior_period=(self.store.active_period(self.account_id,now)
                              or self.store.latest_started_period(self.account_id,now))
                self.store.period_id=prior_period['id'] if prior_period else None
            # A build migration deliberately requires review of new executable terms.
            self._write_policy(policy_path, self.store.settings())

    def settings(self):
        if self.service:
            values=json.loads((self.service.runtime.app_dir / "pocket-policy.json").read_text(encoding="utf-8"))
            values['goal_krw']=self.store.settings().goal_krw
            return PocketSettings.parse(values)
        return self.store.settings()

    @staticmethod
    def _write_policy(path, settings):
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(settings.trading_terms(), ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temporary.replace(path)

    def configure(self, payload):
        previous=self.settings()
        settings = PocketSettings.parse({**asdict(previous), **payload})
        terms_changed=settings.trading_terms()!=previous.trading_terms()
        with self.lock:
            if terms_changed and self.service and self.service.controller.state == "running":
                raise ValueError("실거래를 끈 뒤 예산을 바꿔 주세요.")
            # Never let increasing the budget erase a drawdown/attempt latch.
            self.store.save_settings(settings)
            if self.service and terms_changed:
                self._write_policy(self.service.runtime.app_dir / "pocket-policy.json", settings)
                self.service.gate.set_submission_enabled(False)
            if terms_changed:
                self.review = {}
                if self.schedule:self.schedule.revoke('settings_changed')
            return self.status()

    def strategy_modes(self):
        with self.lock:
            return self._strategy_modes_locked()

    def _strategy_modes_locked(self):
        from .strategy_modes import load_strategy_modes, strategy_mode_view

        runtime = getattr(self.service, "runtime", None) if self.service is not None else None
        if runtime is None or not hasattr(runtime, "app_dir"):
            return strategy_mode_view(connected=False, saved=None, strategy=None)
        path = runtime.app_dir / "trading_config.json"
        saved = None
        if path.is_file():
            try:
                saved = load_strategy_modes(path)
            except ValueError:
                saved = None
        strategy = getattr(getattr(runtime, "config", None), "strategy", None)
        return strategy_mode_view(connected=True, saved=saved, strategy=strategy)

    def configure_strategy_modes(self, payload):
        from .strategy_modes import apply_strategy_modes, parse_strategy_mode_updates, save_strategy_modes

        updates = parse_strategy_mode_updates(payload)
        if self.service is None or not hasattr(getattr(self.service, "runtime", None), "app_dir"):
            raise ValueError("운영 폴더의 trading_config.json에 연결한 뒤 바꿔 주세요.")
        with self.lock:
            controller = getattr(self.service, "controller", None)
            if controller is not None and getattr(controller, "state", "") == "running":
                raise ValueError("실거래를 끈 뒤 전략 모드를 바꿔 주세요.")
            path = self.service.runtime.app_dir / "trading_config.json"
            settings, changed = save_strategy_modes(path, updates)
            if changed:
                updated = apply_strategy_modes(self.service.runtime, settings)
                self.service.runtime = updated
                factory = getattr(self.service, "factory", None)
                if factory is not None:
                    factory.runtime = updated
                self._install_controller_modes(controller, updated)
                gate = getattr(self.service, "gate", None)
                if gate is not None:
                    gate.set_submission_enabled(False)
                self.review = {}
                if self.schedule:
                    self.schedule.revoke("settings_changed")
            return self.status()

    @staticmethod
    def _install_controller_modes(controller, runtime):
        if controller is None:
            return
        flags = {
            "etf_core_mode_enabled": runtime.settings.etf_core_mode_enabled,
            "phase1_guard_enabled": runtime.settings.phase1_guard_enabled,
        }
        if getattr(controller, "trading_settings", None) is not None:
            controller.trading_settings = replace(controller.trading_settings, **flags)
        config = getattr(controller, "config", None)
        if config is not None and getattr(config, "strategy", None) is not None:
            controller.config = replace(config, strategy=replace(config.strategy, **flags))
        base = getattr(controller, "base_config", None)
        if base is not None and getattr(base, "strategy", None) is not None:
            controller.base_config = replace(base, strategy=replace(base.strategy, **flags))

    def _order_check(self, order):
        if getattr(self, "stop_requested", None) and self.stop_requested.is_set():
            return "pocket_operation_stopped"
        if self.schedule and not self.schedule.status()["enabled"]:
            return "pocket_recurring_consent_required"
        reason = self._original_order_check(order) if self._original_order_check else ""
        if reason or order.side != "buy":
            return reason
        try:
            from .production_checks import make_client
            from .production_fees import load_fee_schedule
            settings = self.settings()
            risk = BudgetRiskManager(self.service.runtime.config.risk,settings).config
            from .etf_core_mode import is_core_symbol
            from .strategy_config import StrategyConfig
            strategy = getattr(self.service.runtime.config, "strategy", None)
            from .quant_risk.account_tier import is_small_tier_etf
            core = isinstance(strategy, StrategyConfig) and (
                is_core_symbol(strategy, order.symbol) or is_small_tier_etf(strategy, order.symbol)
            )
            price, qty = order.limit_price, order.qty
            if price is None or qty is None or isinstance(price, bool) or isinstance(qty, bool) or not math.isfinite(price) or not math.isfinite(qty) or not (core or settings.min_price_usd <= price <= settings.max_price_usd) or qty <= 0 or qty != int(qty):
                return "pocket_price_or_quantity"
            fees = load_fee_schedule(self.service.runtime)
            if fees is None:
                return "pocket_fee_required"
            client = make_client(self.service.runtime, read_only=True)
            account = client.get_account(refresh=True)
            positions = client.list_positions(refresh=True)
            pending = client.list_open_orders()
            if pending:
                return "pocket_pending_orders"
            from .account_budget import AccountBudget
            from .cash_first_capacity import check_buy_capacity
            one_share_fee = cents(max(price * fees.commission_rate, fees.minimum_fee_usd), up=True)
            account, capacity = check_buy_capacity(client, account, order.symbol, price, price + one_share_fee)
            if capacity['available_quantity'] < qty:
                return 'pocket_budget_exceeded'
            cash_budget = AccountBudget.from_account(account)
            amount = qty * price
            entry_fee = cents(max(amount * fees.commission_rate, fees.minimum_fee_usd), up=True)
            exposure = sum(p.market_value for p in positions.values())
            from .pocket_policy import POCKET_MAX_OPEN_POSITIONS
            if core:
                # ETF core: keep the cash buffer for multi-share orders, allow 1 whole share
                # whenever spendable cash covers amount + entry_fee, and never add to a held ETF.
                spendable = min(cash_budget.cash_usd, cash_budget.spendable_usd)
                buffer = cash_budget.capital_usd * strategy.etf_core_cash_buffer_pct
                limit = spendable if qty == 1 else spendable - buffer
                if order.symbol in positions or amount + entry_fee > limit:
                    return "pocket_budget_exceeded"
            else:
                maximum = cash_budget.view(risk, exposure_usd=exposure)["max_entry_including_fee_usd"]
                if ((not risk.cash_only_portfolio and len(positions) >= POCKET_MAX_OPEN_POSITIONS)
                        or order.symbol in positions or amount + entry_fee > maximum):
                    return "pocket_budget_exceeded"
            now = datetime.now(UTC)
            reason = self.store.loss_block(self.account_id, account.equity, None, now)
            if reason:
                return reason
            return ""
        except Exception as exc:
            self.health.error("preorder_account",exc)
            return "pocket_account_unavailable"

    def _reserve_attempt(self, order):
        if order.side != "buy":
            return ""
        now = datetime.now(UTC)
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        try:
            settings=self.settings()
            cycle=int(now.timestamp())//(settings.scan_interval_minutes*60)
            return "" if self.store.claim_buy(self.account_id, day, order.symbol, now,
                intent=f"{order.symbol}:{cycle}",max_attempts=settings.daily_attempt_limit) else "pocket_daily_attempt_limit"
        except Exception:
            return "pocket_attempt_store_unavailable"

    def refresh(self):
        with self.lock:
            if not self.service:
                return self.status()
            try:
                from .production_checks import make_client
                reader = make_client(self.service.runtime, read_only=True)
                now = datetime.now(UTC)
                account = reader.get_account(refresh=True)
                positions = reader.list_positions(refresh=True)
                pending = reader.list_open_orders()
                if not all(math.isfinite(v) and v >= 0 for v in (account.equity, account.cash, account.buying_power)):
                    raise ValueError("invalid_account")
                self.account = account
                self.account_valuation = getattr(reader,"last_equity_evidence",{})
                self.positions = [{"symbol": p.symbol, "qty": p.qty, "entry": p.avg_entry_price,
                    "value": p.market_value, "pnl": p.market_value-p.avg_entry_price*p.qty} for p in positions.values()]
                self.open_orders = [{"symbol": o.symbol, "side": o.side, "qty": o.remaining_quantity,
                    "price": o.limit_price} for o in pending]
                self.last_block = self.store.loss_block(self.account_id, account.equity, None, now) if self.store.history(self.account_id) else ""
                self.store.observe(self.account_id, account, now)
                self.last_scan = now.isoformat()
                self.error = ""
            except Exception as exc:
                self.health.error("account_refresh",exc)
                self.error = "계좌 조회에 실패했습니다. 주문을 보류하고 다시 확인합니다."
            else:
                self.health.mark("account_refresh")
                # The rolling fills display is separate from fresh holdings,
                # pending orders and the broker-backed ownership gate.
                try:
                    history = reader.list_order_history((now-timedelta(days=30)).strftime("%Y%m%d"), now.strftime("%Y%m%d"))
                    self.trades = [{"at": o.submitted_at.isoformat() if o.submitted_at else "", "symbol": o.symbol,
                        "side": o.side, "qty": o.filled_quantity, "price": o.average_fill_price,
                        "status": o.status} for o in history if o.filled_quantity > 0 and o.is_original_order]
                except (BrokerRequestError, OSError) as exc:
                    self.trade_history_stale = True
                    self.health.error("trade_history_refresh", exc)
                else:
                    self.trade_history_checked_at = datetime.now(UTC).isoformat()
                    self.trade_history_stale = False
                    self.health.mark("trade_history_refresh")
                if self.service.runtime.config.risk.cash_only_portfolio:
                    budget=self._budget_view(BudgetRiskManager(self.service.runtime.config.risk,self.settings()))
                    # A refreshed balance can remove an automatic cash pause,
                    # but cannot resume a manual pause or create approval.
                    cash_blocked=(budget['status']!='available' or budget.get('new_buy_capacity_below_minimum') is True)
                    self.service.sync_entry_blockers(["budget_cannot_afford_minimum_share"] if cash_blocked else [])
            return self.status()

    def prepare_on(self):
        with self.lock:
            if not self.service:
                raise ValueError("PC 실행판에서 기존 실거래 폴더를 먼저 연결해 주세요.")
            self.refresh()
            self.review = self.service.prepare_start()
            # A recurring consent may be reviewed outside market hours. All
            # other blockers remain mandatory, and daily start checks stay intact.
            self.review["blockers"] = [b for b in self.review.get("blockers", []) if b != "outside_regular_session"]
            if not self.review["blockers"]:
                self.review["status"] = "ready_for_explicit_approval"
            if self.error:
                self.review = {"status": "blocked", "blockers": ["pocket_account_unavailable"]}
            elif self.last_block and self.last_block != "pocket_period_expired":
                self.review = {"status": "blocked", "blockers": [self.last_block]}
            return self.status()

    def turn_on(self, digest, accepted):
        with self.lock:
            if not self.service or accepted is not True or not digest or digest != self.review.get("review_digest") or self.review.get("blockers"):
                raise ValueError("실거래 켜기를 눌러 표시된 계좌·한도를 확인해 주세요.")
            # Freshly re-check every non-time condition before saving consent.
            previous_binding = self.review.get("binding")
            checked = self.service.prepare_start()
            blockers = [b for b in checked.get("blockers", []) if b != "outside_regular_session"]
            if blockers or checked.get("binding") != previous_binding:
                self.review = {"blockers": blockers or ["preflight_review_changed"]}
                return self.status()
            self.stop_requested.clear()
            period=self.store.active_period(self.account_id,datetime.now(UTC))
            consent=self.schedule.arm(checked["binding"],period=period)
            try:
                equity=(checked.get('account') or {}).get('equity',self.account.equity)
                self.store.begin_period(self.account_id,consent,equity)
            except Exception:
                self.schedule.revoke('period_start_failed')
                raise
            self.last_block=""
            self.review = {}
            return self.status()

    def turn_off(self):
        # Disable submissions immediately, even if another worker is in a slow broker read.
        self.stop_requested.set()
        if self.service:
            self.service.gate.set_submission_enabled(False)
            self.service.gate.set_entries_enabled(False)
        with self.lock:
            if self.service:
                self.service.shutdown()
            if self.schedule:
                self.schedule.revoke('user_turned_off')
            self.review = {}
            return self.status()

    def configure_fees(self, data):
        if not self.service:
            raise ValueError("실제 계좌를 먼저 연결해 주세요.")
        from .production_fees import FeeScheduleInput
        PocketSettings.parse({k:data.get(k) for k in ("commission_pct","minimum_fee_usd","sell_tax_pct")})
        with self.lock:
            if self.schedule:
                self.schedule.revoke('fee_profile_changed')
            result = self.service.configure_fee_profile(FeeScheduleInput(data["commission_pct"]/100,
                data["minimum_fee_usd"], data["sell_tax_pct"]/100, str(data.get("source", ""))[:2000],
                effective_from=str(data.get("effective_from", "")), effective_to=str(data.get("effective_to", ""))))
            self.review = {} if result.get("status") == "draft_changed" else result
            return self.status()

    def import_cashflows(self, data):
        if not self.service:
            raise ValueError('실제 계좌를 먼저 연결해 주세요.')
        with self.lock:
            if self.service.controller.state=='running' or (self.schedule and self.schedule.read().get('enabled')):
                raise ValueError('자동운용을 끈 뒤 확인한 입출금 내역을 등록해 주세요.')
            try:
                self.cashflow_import=self.store.import_cashflows(self.account_id,data.get('csv'),
                    data.get('source_label'),data.get('reviewed'),datetime.now(UTC))
            except ValueError as exc:
                raise ValueError('입출금의 고유번호·시각·통화·금액·종류와 원본 확인을 점검해 주세요. 기존 번호의 내용을 덮어쓸 수 없습니다.') from exc
            return self.refresh()

    def _budget_view(self, manager):
        from .account_budget import AccountBudget
        from .etf_core_mode import etf_core_enabled
        from .pocket_policy import POCKET_MAX_OPEN_POSITIONS
        from .strategy_config import StrategyConfig
        if not self.account or not manager or self.error:
            return {'mode': 'account_cash', 'status': 'account_unavailable', 'purchase_cash_usd': None}
        try:
            cash_budget = AccountBudget.from_account(self.account)
            view=cash_budget.view(manager.config, pending=bool(self.open_orders),
                    exposure_usd=sum(p['value'] for p in self.positions))
            strategy = getattr(getattr(getattr(self.service, "runtime", None), "config", None), "strategy", None)
            if isinstance(strategy, StrategyConfig) and etf_core_enabled(strategy):
                spendable = 0.0 if self.open_orders else max(0.0, min(cash_budget.cash_usd, cash_budget.spendable_usd))
                view = {
                    **view,
                    'etf_core_mode': True,
                    'cash_buffer_usd': 0.0,
                    'purchase_cash_usd': spendable,
                    'max_entry_including_fee_usd': spendable,
                }
            minimum=max(self.settings().min_price_usd, manager.config.min_order_notional)
            return {**view,
                    'minimum_entry_price_usd': minimum,
                    'new_buy_capacity_below_minimum': (not self.open_orders
                        and view['max_entry_including_fee_usd'] < minimum),
                    'position_slot_limit': None if manager.config.cash_only_portfolio else POCKET_MAX_OPEN_POSITIONS,
                    'status': 'available', 'checked_at': self.last_scan}
        except ValueError:
            return {'mode': 'account_cash', 'status': 'account_invalid', 'purchase_cash_usd': None}

    def _status_locked(self):
        with self.lock:
            settings = self.settings()
            service_state = self.service.status() if self.service else {}
            on = bool(service_state.get("status") == "running" and service_state.get("submission_enabled") and not service_state.get("authorization_warning"))
            history = self.store.history(self.account_id) if self.account_id else []
            change = self.account.equity-history[0]["equity"] if history and self.account else None
            reasons = list(self.review.get("blockers", []))
            from .pocket_schedule import idle_unmonitored
            automatic = self.schedule.status() if self.schedule else {"enabled": False}
            active_period=self.store.active_period(self.account_id,datetime.now(UTC)) if self.account_id else None
            if self.account_id and not active_period and not automatic.get("enabled"):
                latest=self.store.latest_started_period(self.account_id,datetime.now(UTC))
                if latest and datetime.fromisoformat(latest['expires_at']) <= datetime.now(UTC):
                    automatic={**automatic, "expired_at":latest['expires_at'],
                        "message":"30일 자동운용 기간이 끝났습니다."}
            automatic={**automatic, "unmonitored_positions": automatic.get("unmonitored_positions") or idle_unmonitored(),
                       "entries_enabled": bool(on and service_state.get("entries_enabled")),
                       "entry_blockers": list(service_state.get("entry_blockers") or [])}
            reasons.extend(b for b in automatic.get("blockers", []) if b not in reasons)
            if (self.last_block and self.last_block not in reasons
                    and not (self.last_block=='pocket_period_expired' and self.review.get('status')=='ready_for_explicit_approval')):
                reasons.append(self.last_block)
            results = self.service.controller.last_results if self.service else []
            decisions = [decision_view(result) for result in results[-20:]]
            selection = getattr(self.service.controller,'last_selection_report',None) if self.service else None
            selection_view = ({'status':selection.status,'universe':selection.universe_id,
                'inspected':selection.shortlist_count,'selected':list(selection.selected_symbols),
                'reasons':list(selection.blocked_reasons),'warnings':list(selection.warnings)[:120]} if selection else None)
            manager=BudgetRiskManager(self.service.runtime.config.risk,settings) if self.service else None
            limits=({'position_pct':manager.config.max_position_pct*100,
                'min_roundtrip_cost_usd':manager.config.estimated_roundtrip_minimum_cost_usd,
                'total_pct':None if manager.config.cash_only_portfolio else (manager.config.max_total_exposure_pct or 0)*100,
                'trade_loss_krw':(settings.capital_for(self.account) if self.account else 0)*manager.config.risk_per_trade_pct*settings.fx_krw} if manager else
                {'position_pct':0,'total_pct':0,'trade_loss_krw':0})
            from .production_fees import load_fee_schedule
            fees = load_fee_schedule(self.service.runtime) if self.service else None
            return {"connected": self.service is not None, "on": on, "automatic": automatic, "settings": asdict(settings),
                "activity":{"mode":settings.activity_mode,"scan_interval_minutes":settings.scan_interval_minutes,
                    "max_daily_buy_attempts":settings.daily_attempt_limit,"candidate_limit":settings.shortlist_limit,
                    "daily_loss_pct":2,"period_loss_pct":6,"forced_buy":False},
                "fee_profile": {"estimated": fees.source_kind in ("user_accepted_estimate", "broker_observed_estimate"),
                    "estimate_source": fees.source_kind,
                    "evidence_trade_count": getattr(fees, "evidence_trade_count", None),
                    "evidence_checked_at": getattr(fees, "evidence_checked_at", ""),
                    "sell_charge_floor_usd": getattr(fees, "sell_charge_floor_usd", None),
                    "commission_pct": fees.commission_rate*100, "minimum_fee_usd": fees.minimum_fee_usd,
                    "sell_tax_pct": fees.tax_rate*100,"effective_from":fees.effective_from,
                    "effective_to":fees.effective_to} if fees else None,
                "account_masked": "****"+self.service.runtime.config.kis.account_no[-4:] if self.service else "",
                "account_budget": self._budget_view(manager),
                "account_valuation": self.account_valuation,
                "cash_usd": self.account.cash if self.account else None,
                "equity_usd": self.account.equity if self.account else None,
                "change_usd": change,
                "cashflow_performance":self.store.cashflow_performance(self.account_id,self.account.equity,datetime.now(UTC)) if self.account_id and self.account else None,
                "cashflow_import":self.cashflow_import,
                "positions": self.positions, "trades": self.trades,
                "trade_history": {"stale":self.trade_history_stale,"checked_at":self.trade_history_checked_at},
                "open_orders": self.open_orders, "history": history[::max(1,len(history)//120)],
                "last_scan": self.last_scan, "error": self.error, "decisions": decisions,
                "last_broker_rejection": self._last_broker_rejection_view(),
                "trading_activity": self._trading_activity_locked(automatic),
                "can_confirm": self.review.get("status") == "ready_for_explicit_approval" and not reasons,
                "period_expires_at":active_period['expires_at'] if active_period else '',
                "review_digest": self.review.get("review_digest", ""),
                "blockers": [BLOCKERS.get(str(r), "운영 조건이 충족되지 않았습니다. 연결 설정을 확인해 주세요.") for r in reasons],
                "blocker_codes": reasons, "expires_at": self.review.get("approval_window", {}).get("expires_at", ""),
                "approval_status": BLOCKERS.get(str(service_state.get("approval_status")), "계좌 연결 후 확인"),
                "limits": limits, "selection":selection_view,
                "cash_universe": getattr(getattr(getattr(self.service, 'factory', None), 'cached_market', None), 'cash_universe_report', None),
                "health":self.health.snapshot(),
                "research":self.research.status() if self.research else {'enabled':False},
                "strategy_modes": self._strategy_modes_locked(),
                "build_id":__import__('nasdaq_auto_trader.production_runtime',fromlist=['BUILD_ID']).BUILD_ID,
                "last_trade_cycle":getattr(self.service.controller,'last_run_at',None).isoformat() if self.service and getattr(self.service.controller,'last_run_at',None) else '',
                "next_trade_cycle":getattr(self.service.controller,'next_run_at',None).isoformat() if self.service and getattr(self.service.controller,'next_run_at',None) else '', 
                "effective_limits": self.review.get("effective_limits", {}),
                "holding_exit_policy": self.review.get("holding_exit_policy", {}),
                "net_cost_policy": self.review.get("net_cost_policy", {}),
                "actual_fee_observations": self._fee_observation_summary()}

    def _fee_observation_summary(self):
        if self.service is None:
            return {"status": "not_connected"}
        try:
            from .net_execution_costs import build_cost_model
            model = build_cost_model(self.service.runtime, self.settings())
            return ({**model.observations.summary(), "fresh_for_entry": model.observations.fresh(datetime.now(UTC))}
                    if model.observations else {"status": "unavailable; new buys blocked"})
        except (AttributeError, OSError, ValueError):
            return {"status": "unavailable; new buys blocked"}

    def _observe_unmonitored_positions(self):
        # Evidence only (audit log + /api/state). It never places or changes orders, never touches
        # consent, and a failure here must never be treated as a trading error (which revokes consent).
        try:
            if self.schedule:
                self.schedule.observe_unmonitored(
                    [p.get('symbol') for p in self.positions if (p.get('qty') or 0) > 0],
                    self.service.controller.state == 'running')
        except Exception:
            pass

    def tick(self):
        if not self.service:return
        with self.lock:
            try:
                if self.schedule:self.schedule.tick(self.stop_requested.is_set,
                    lambda:self.last_block or ("pocket_account_unavailable" if self.error else ""))
                self._observe_unmonitored_positions()
                status=self.service.status()
                if status.get('authorization_warning'):
                    self.service.gate.set_submission_enabled(False)
                    self.service.shutdown()
                    from .market_hours import regular_market_session
                    if self.schedule and regular_market_session().is_open:
                        self.schedule.revoke('authorization_condition_changed')
                        self.error='운영 승인 조건이 바뀌었습니다. 표시된 조건을 다시 확인해 주세요.'
                    return
                if self.service.controller.is_due():
                    self.health.mark('trading','running')
                    self.service.controller.run_operating_cycle()
                    self.health.mark('trading',details={'results':len(self.service.controller.last_results)})
            except Exception as exc:
                self.health.error('trading',exc)
                from .broker_failure_policy import broker_diagnostics, is_recoverable_entry_rejection
                from .engine_errors import PreOrderCycleError
                if is_recoverable_entry_rejection(exc):
                    self._keep_monitoring_after_entry_rejection(exc, broker_diagnostics(exc))
                    return
                self.service.gate.set_submission_enabled(False)
                self.service.shutdown()
                if isinstance(exc,(PreOrderCycleError,TimeoutError,ConnectionError)):
                    self.error='조회가 지연되어 주문을 보류했습니다. 자동으로 다시 확인합니다.'
                else:
                    if self.schedule:self.schedule.revoke('operating_error')
                    self.error='운영 오류로 주문을 중지했습니다. 진단 기록을 확인해 주세요.'

    def _keep_monitoring_after_entry_rejection(self, exc, diagnostics):
        from .brokers.kis_diagnostics import public_diagnostics
        from .order_rejection_guard import OrderRejectionGuard, rejection_guard_path
        safe = public_diagnostics(diagnostics)
        self.last_broker_rejection = safe
        symbol = str(safe.get("symbol") or "")
        runtime = getattr(self.service, "runtime", None)
        session_path = getattr(runtime, "session_path", None)
        if symbol:
            OrderRejectionGuard(rejection_guard_path(session_path)).record_buy_rejection(
                symbol, datetime.now(UTC), {**safe, "symbol": symbol, "side": "buy"},
            )
        controller = getattr(self.service, "controller", None)
        if controller is not None and getattr(controller, "state", "") == "paused":
            resume = getattr(controller, "resume", None)
            if callable(resume):
                resume()
        gate = getattr(self.service, "gate", None)
        if gate is not None and getattr(self.service.controller, "state", "") == "running":
            gate.set_submission_enabled(True)
        code = safe.get("msg_cd") or getattr(exc, "code", "")
        message = safe.get("msg1") or ""
        detail = " ".join(part for part in (str(code), str(message)) if part)
        self.error = (
            f"신규 매수 주문이 증권사에서 거절되었습니다. 보유 종목 감시는 계속합니다. {detail}"
        ).strip()

    def _trading_activity_locked(self, automatic):
        try:
            from .trading_activity_health import trading_activity_summary
            runtime = getattr(self.service, "runtime", None) if self.service else None
            if runtime is None:
                return {"status": "unavailable"}
            return trading_activity_summary(
                runtime.session_path,
                runtime.state_root / "ai_quant_lab" / "audit.jsonl",
                automatic_enabled=bool((automatic or {}).get("enabled")),
                consent_expires_at=(automatic or {}).get("expires_at") or None,
            )
        except Exception:  # noqa: BLE001 - diagnostics must never break status
            return {"status": "unavailable"}

    def _last_broker_rejection_view(self):
        from .brokers.kis_diagnostics import public_diagnostics
        from .order_rejection_guard import OrderRejectionGuard, rejection_guard_path
        if self.last_broker_rejection:
            return public_diagnostics(self.last_broker_rejection)
        runtime = getattr(getattr(self, "service", None), "runtime", None)
        snapshot = OrderRejectionGuard(rejection_guard_path(getattr(runtime, "session_path", None))).snapshot()
        last = public_diagnostics(snapshot.get("last_rejection") or {})
        if last:
            return last
        for result in reversed(getattr(getattr(self.service, "controller", None), "last_results", []) or []):
            response = result.get("response") or {}
            broker = response.get("broker_response") if isinstance(response, dict) else None
            payload = broker if isinstance(broker, dict) else response
            if isinstance(payload, dict) and (payload.get("status") == "rejected" or payload.get("msg_cd")):
                view = public_diagnostics({
                    "msg_cd": payload.get("msg_cd"), "msg1": payload.get("msg1"),
                    "rt_cd": payload.get("rt_cd"), "symbol": result.get("symbol"),
                    "exchange": payload.get("exchange"),
                })
                if view:
                    return view
        health = self.health.snapshot().get("last_error") or {}
        return public_diagnostics(health.get("broker") or {})

    def export_csv(self):
        with self.lock:
            out = io.StringIO(newline="")
            writer = csv.writer(out)
            writer.writerow(["주문시각(UTC)","종목","매매","체결수량","평균체결가(USD)","상태"])
            for t in self.trades:
                writer.writerow([t["at"],t["symbol"],"매수" if t["side"]=="buy" else "매도",t["qty"],t["price"],t["status"]])
            return "\ufeff"+out.getvalue()

    def _insight_roots(self):
        roots = [self.launch_state_dir]
        runtime = getattr(self.service, "runtime", None) if self.service else None
        if runtime is not None:
            state_root = getattr(runtime, "state_root", None)
            app_dir = getattr(runtime, "app_dir", None)
            if state_root:
                roots.append(Path(state_root) / "pocket_web")
                roots.append(Path(state_root) / "data")
            if app_dir:
                roots.append(Path(app_dir) / "data")
        return roots

    def performance(self):
        # File reads stay outside the trading lock. Nothing here calls the broker.
        with self.lock:
            positions = [dict(row) for row in self.positions]
            fills = [dict(row) for row in self.trades]
            known = self.service is not None and self.account is not None and not self.error
            fills_stale = bool(self.trade_history_stale)
            roots = self._insight_roots()
            try:
                fx = self.settings().fx_krw
            except Exception:
                fx = None
        try:
            return performance_document(
                roots, positions=positions, positions_known=known, fx_krw=fx,
                fills=fills, fills_stale=fills_stale, now=datetime.now(UTC),
            )
        except Exception as exc:
            self.health.error("performance", exc)
            from .performance_insights import error_document
            return error_document("unexpected", positions, known, fx)

    def _comparison_roots(self):
        roots = [self.launch_state_dir, self.launch_state_dir / "reports"]
        runtime = getattr(self.service, "runtime", None) if self.service else None
        if runtime is not None:
            state_root = getattr(runtime, "state_root", None)
            app_dir = getattr(runtime, "app_dir", None)
            if state_root:
                roots.append(Path(state_root) / "logs")
            if app_dir:
                roots.append(Path(app_dir) / "logs")
        return roots

    def comparison(self):
        with self.lock:
            roots = self._comparison_roots()
        try:
            return comparison_document(roots)
        except Exception as exc:
            self.health.error("comparison", exc)
            return {
                "status": "error", "detail": "unexpected", "paper": None, "backtest": None,
                "delta": None, "message": "비교 결과를 읽지 못했습니다.",
            }

    def status(self):
        if not self.lock.acquire(blocking=False):
            return {**self.cached_status,'busy':True}
        try:
            value=self._status_locked()
            self.cached_status=value
            return value
        except Exception as exc:
            self.health.error('status',exc)
            return {**self.cached_status,'error':'상태 점검이 지연되었습니다. 진단 기록을 확인해 주세요.',
                    'health':self.health.snapshot(),'stale':True}
        finally:self.lock.release()
