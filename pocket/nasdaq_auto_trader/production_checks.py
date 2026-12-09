"""Read-only readiness and public review for the formal production profile."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import asdict, replace
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from .ai_quant_lab.types import JsonObject
from .automatic_risk import AutomaticRiskLimits, resolve_automatic_risk_limits
from .broker import KISCredentials
from .brokers.common import BrokerRequestError
from .brokers.kis_client import KISClient
from .live_canary_preflight import KISPreflightTransportClient
from .live_session_authorization import LIVE_SESSION_CONFIRMATION
from .market_hours import EASTERN, regular_market_session
from .models import OrderRequest
from .production_account import ProductionUSDClient, usd_account_snapshot, usd_settlement_snapshot
from .production_authorization import ProductionBinding
from .production_fees import load_fee_schedule
from .production_ownership import (
    ProductionSessionStore,
    foreign_portfolio_counts,
    owned_position,
)
from .production_runtime import (
    BUILD_ID,
    SPEC_DIGEST,
    STRATEGY_ID,
    STRATEGY_VERSION,
    ProductionRuntime,
)
from .quant_data.symbol_selector import ResolvedStrategy, resolve_strategy
from .quant_data.universe_snapshot import load_default_universe, universe_freshness, UniverseSnapshotError
from .trading_session_store import SessionStoreError


class ProductionReadOnlyClient(KISPreflightTransportClient):
    _ALLOWED_TRANSPORT = KISPreflightTransportClient._ALLOWED_TRANSPORT | frozenset({
        ("GET", "/uapi/overseas-stock/v1/trading/inquire-ccnl"),
        ("GET", "/uapi/overseas-price/v1/quotations/dailyprice"),
        ("GET", "/uapi/overseas-price/v1/quotations/inquire-asking-price"),
        ("GET", "/uapi/overseas-price/v1/quotations/inquire-search"),
        ("GET", "/uapi/overseas-stock/v1/ranking/trade-vol"),
        ("GET", "/uapi/overseas-stock/v1/trading/inquire-psamount"),
    })

    def get_account(self, refresh=False):
        account,self.last_equity_evidence=usd_settlement_snapshot(
            self._inquire_present_balance(refresh=refresh),self.list_positions(refresh=refresh),self.credentials.currency)
        return account


def artifacts(runtime: ProductionRuntime) -> tuple[Path, ...]:
    resolved = resolve_strategy("live", runtime.paths)
    spec_name = (f"{resolved.spec.strategy_id}-{resolved.spec.version}.json"
                 if isinstance(resolved, ResolvedStrategy) else f"{STRATEGY_ID}-{STRATEGY_VERSION}.json")
    return (runtime.app_dir / "config.operating.json", runtime.app_dir / "trading_config.json",
            runtime.app_dir / "fee-review.json", runtime.app_dir / "fee-estimate-evidence.json",
            runtime.app_dir / "credential-source.txt",
            runtime.paths.promoted_path,
            runtime.paths.spec_dir / spec_name,
            runtime.paths.root / "ai_quant_config.json",
            runtime.app_dir / "pocket-policy.json", runtime.app_dir / "universe-policy.json",
            *tuple(sorted(Path(__file__).parent.rglob("*.py"))))


def fee_confirmed(runtime: ProductionRuntime) -> bool:
    return load_fee_schedule(runtime) is not None


def make_client(runtime: ProductionRuntime, *, read_only: bool) -> KISClient:
    kis = runtime.config.kis
    credentials = KISCredentials(kis.app_key, kis.app_secret, kis.account_no,
                                 kis.account_product_code, paper=False,
                                 order_exchange_code=kis.order_exchange_code,
                                 price_exchange_code=kis.price_exchange_code,
                                 currency=kis.currency, timeout=kis.timeout)
    client = ProductionReadOnlyClient(credentials) if read_only else ProductionUSDClient(credentials)
    client._token_cache_path = runtime.token_cache
    client._broker_lease_path = runtime.original_data / "live_canary" / "broker-live-owner.lock"
    return client


def conflicting_processes(runtime: ProductionRuntime) -> list[str]:
    if os.name != "nt":
        return []
    command = ("Get-CimInstance Win32_Process | Where-Object { "
               "$_.Name -like '*NasdaqAutoTrader*' -and $_.ProcessId -ne "
               + str(os.getpid()) + " } | Select-Object ProcessId,Name,ExecutablePath | ConvertTo-Json -Compress")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, timeout=15, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return ["process_state_unavailable"]
    if result.returncode != 0:
        return ["process_state_unavailable"]
    if not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return ["process_state_unavailable"]
    rows = payload if isinstance(payload, list) else [payload]
    conflicts: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("ProcessId"):
            return ["process_state_unavailable"]
        conflicts.append(str(row.get("ExecutablePath") or (
            "unknown_path:" + str(row.get("Name", "NasdaqAutoTrader")) + ":pid=" + str(row["ProcessId"]))))
    return conflicts


def _readonly_portfolio_counts(runtime: ProductionRuntime) -> tuple[int, int, int, int]:
    held = pending = foreign_held = foreign_pending = 0
    receipts = ProductionSessionStore(runtime.session_path,
        ProductionBinding.capture(runtime.executable, runtime.config, runtime.settings).account_digest
    ).managed_receipts()
    for exchange in ("NASD", "NYSE", "AMEX"):
        scoped = replace(runtime, config=replace(runtime.config, kis=replace(
            runtime.config.kis, order_exchange_code=exchange,
        )))
        reader = make_client(scoped, read_only=True)
        positions, orders = reader.list_positions(refresh=True), reader.list_open_orders()
        held += len(positions)
        pending += len(orders)
        history = reader.list_order_history(
            min(item.market_date for item in receipts).replace("-", ""),
            datetime.now(UTC).astimezone(EASTERN).date().strftime("%Y%m%d"),
        ) if receipts and (positions or orders) else ()
        unknown_positions, unknown_orders = foreign_portfolio_counts(positions, orders, (receipts, history))
        foreign_held += unknown_positions
        foreign_pending += unknown_orders
    return held, pending, foreign_held, foreign_pending


def owned_sell_block(runtime: ProductionRuntime, order: OrderRequest) -> str:
    if order.side != "sell":
        return ""
    try:
        receipts = ProductionSessionStore(runtime.session_path,
            ProductionBinding.capture(runtime.executable, runtime.config, runtime.settings).account_digest
        ).managed_receipts()
        scoped = tuple(item for item in receipts if item.symbol == order.symbol)
        if not scoped:
            return "production_position_not_owned"
        reader = make_client(runtime, read_only=True)
        positions = reader.list_positions(refresh=True)
        position = positions.get(order.symbol)
        if position is None or order.qty is None or not 0 < order.qty <= position.qty:
            return "production_position_not_owned"
        history = reader.list_order_history(
            min(item.market_date for item in scoped).replace("-", ""),
            datetime.now(UTC).astimezone(EASTERN).date().strftime("%Y%m%d"),
        )
        return "" if owned_position(position, scoped, history) else "production_position_not_owned"
    except (SessionStoreError, BrokerRequestError, OSError, ValueError):
        return "production_ownership_reconciliation_unavailable"


def preflight(runtime: ProductionRuntime, now: datetime | None = None) -> JsonObject:
    checked = now or datetime.now(UTC)
    blockers: list[str] = []
    entry_blockers: list[str] = []
    binding = ProductionBinding.capture(runtime.executable, runtime.config, runtime.settings,
                                        artifacts=artifacts(runtime))
    resolved = resolve_strategy("live", runtime.paths)
    if not isinstance(resolved, ResolvedStrategy):
        blockers.append(resolved.reason)
        limits = None
    else:
        # The exact approved manifest/spec is bound to the user's consent.
        limits = resolve_automatic_risk_limits(runtime.paths, resolved, candidate_risk=runtime.config.risk)
        if not isinstance(limits, AutomaticRiskLimits):
            blockers.append(limits.reason)
            limits = None
    try:
        freshness = universe_freshness(load_default_universe(), "live", checked.date())
        if freshness.blocked_reason:blockers.append(freshness.blocked_reason)
    except UniverseSnapshotError as exc:blockers.append(exc.reason)
    if not regular_market_session(checked).is_open:
        blockers.append("outside_regular_session")
    if not fee_confirmed(runtime):
        blockers.append("actual_fee_review_required")
    conflicts = conflicting_processes(runtime)
    if conflicts:
        blockers.append("other_trader_process_present")
    account: JsonObject = {}
    cash_entry_budget = None
    held, pending = 0, 0
    try:
        client = make_client(runtime, read_only=True)
        snapshot = client.get_account(refresh=True)
        if (not all(type(value) in (int, float) and isfinite(value) and value >= 0
                    for value in (snapshot.cash, snapshot.equity, snapshot.buying_power))
                or snapshot.equity < snapshot.cash):
            raise ValueError("invalid_account")
        account = asdict(snapshot)
        policy_path=runtime.app_dir / "pocket-policy.json"
        minimum_unaffordable = False
        pocket_policy_available = policy_path.is_file()
        if pocket_policy_available:
            from .pocket_policy import PocketSettings, BudgetRiskManager
            policy=PocketSettings.parse(json.loads(policy_path.read_text(encoding="utf-8")))
            bounded=BudgetRiskManager(runtime.config.risk,policy)
            capital=policy.capital_for(snapshot)
            single=min(capital*bounded.config.max_position_pct,
                runtime.config.risk.max_order_notional or float('inf'), snapshot.buying_power, snapshot.cash-capital*bounded.config.min_cash_buffer_pct)
            minimum=max(policy.min_price_usd,runtime.config.risk.min_order_notional)
            minimum_unaffordable = single < minimum
        held, pending, foreign_held, foreign_pending = _readonly_portfolio_counts(runtime)
        if pocket_policy_available and bounded.config.cash_only_portfolio and bounded.config.max_total_exposure_pct is None:
            from .account_budget import AccountBudget

            view = AccountBudget.from_account(snapshot).view(bounded.config, pending=bool(pending))
            cash_entry_budget = {
                "cash_usd": view["cash_usd"],
                "spendable_cash_usd": view["spendable_cash_usd"],
                "cash_buffer_usd": view["cash_buffer_usd"],
                "max_entry_including_fee_usd": view["max_entry_including_fee_usd"],
                "minimum_entry_price_usd": minimum,
                "pending_orders_block_new_buys": view["pending_orders_block_new_buys"],
            }
        if foreign_held:
            blockers.append("existing_positions_require_separate_management_review")
        if foreign_pending:
            blockers.append("existing_open_orders_require_reconciliation")
        # Exhausting buy capacity does not waive ownership or grant a new
        # authorization. In the reviewed cash-only Pocket runtime, managed
        # positive-equity positions can still need protective sell monitoring.
        managed_cash_only_book = (
            policy_path.is_file() and runtime.config.mode == "live" and runtime.config.broker == "kis"
            and runtime.config.risk.cash_only_portfolio is True
            and held > 0 and not foreign_held and not foreign_pending and snapshot.equity > 0
        )
        if minimum_unaffordable:
            target = entry_blockers if managed_cash_only_book else blockers
            target.append("budget_cannot_afford_minimum_share")
        if snapshot.equity <= 0 or (snapshot.cash <= 0 and not managed_cash_only_book):
            blockers.append("account_funding_required")
    except (BrokerRequestError, OSError, ValueError):
        blockers.append("kis_readonly_account_unavailable")
    except SessionStoreError as exc:
        blockers.append(exc.reason)
    effective: JsonObject = {
        "quantity_method": "cost_inclusive_integer_risk_budget" if runtime.settings.integer_quantity_enabled else "fixed_quantity", "order_qty": runtime.settings.order_qty,
        "max_position_qty": runtime.settings.max_position_qty,
        "additional_buy_allowed": runtime.settings.allow_additional_buy,
        "single_position_pct": min(runtime.config.risk.max_position_pct, limits.max_single_position_pct)
        if limits is not None else None,
        "total_exposure_pct": limits.max_total_exposure_pct if limits is not None else None,
        "portfolio_funding_mode": "cash_only" if runtime.config.risk.cash_only_portfolio else "cash_and_total_exposure",
        "entry_blockers": entry_blockers,
        "order_amount_usd": min(runtime.config.risk.max_order_notional or float("inf"), limits.max_order_notional)
        if limits is not None else None,
        "risk_per_trade_pct": min(runtime.config.risk.risk_per_trade_pct, limits.risk_per_trade_pct)
        if limits is not None else None,
        "daily_loss_pct": min(runtime.settings.max_daily_loss_rate / 100, limits.max_daily_loss_pct)
        if limits is not None else None,
        "fixed_stop_loss_pct": runtime.config.strategy.stop_loss_pct,
        "precedence": "all_gates_apply;strictest_limit_wins",
        "sources": [str(runtime.app_dir / "config.operating.json"),
                    str(runtime.app_dir / "trading_config.json"), str(runtime.paths.ai_config_path),
                    str(runtime.paths.spec_dir / f"{resolved.spec.strategy_id}-{resolved.spec.version}.json") if isinstance(resolved, ResolvedStrategy) else 'strategy_unresolved'],
        "reference_single_position_limit": (account.get("equity", 0) or 0) * (min(runtime.config.risk.max_position_pct, limits.max_single_position_pct) if limits else 0),
        "account_cash_entry_budget": cash_entry_budget,
    }
    conditions: JsonObject = {
        "build_id": BUILD_ID, "executable": str(runtime.executable),
        "executable_sha256": binding.executable_sha256,
        "account_masked": "****" + runtime.config.kis.account_no[-4:],
        "account_binding": binding.account_digest,
        "strategy_id": resolved.spec.strategy_id if isinstance(resolved, ResolvedStrategy) else None,
        "strategy_version": resolved.spec.version if isinstance(resolved, ResolvedStrategy) else None,
        "strategy_digest": resolved.spec_digest if isinstance(resolved, ResolvedStrategy) else None,
        "risk": asdict(runtime.config.risk),
        "strategy_composition": {"selection_role":"approved cross-sectional ranker",
            "execution_role":"TechnicalStrategy technical entry and protective exits",
            "technical_parameters":asdict(runtime.config.strategy),
            "validation_scope":"legacy ranker approval; combined ranking/execution requires independent replay and forward evidence"},
        "account_budget_policy": {
            "mode": "account_cash", "currency": "USD",
            "purchase_ceiling": "fresh deposited USD cash and symbol-specific available amount/quantity; includes entry fees and cash reserve",
            "allocation_and_trade_risk_basis": "USD net assets = settlement cash - unsettled buy debits + unsettled sale credits + held value; unsettled sale credits cannot fund buys",
            "fixed_krw_budget": "not used for live sizing; exchange rate only affects display",
            "pending_orders": "new buys blocked until reconciliation; cycle reservations retained",
            "portfolio_funding_mode": "cash_only" if runtime.config.risk.cash_only_portfolio else "cash_and_total_exposure",
            "fixed_total_exposure_pct": limits.max_total_exposure_pct if limits is not None else None,
            "holding_count_rule": ("no_fixed_count_cap; an already-held symbol is not added to"
                if runtime.config.risk.cash_only_portfolio else "existing_approved_policy"),
            "loss_limits": "daily 2% and period 6% of their frozen equity baselines; existing halts retained"},
        "loss_accounting_policy":"registered external USD flows subtracted; genuine loss and legacy halts retained; only evidence-backed false loss events corrected",
        "automatic_limits": asdict(limits) if limits is not None else None,
        "effective_limits": effective,
        "daily_loss_gui_pct": runtime.settings.max_daily_loss_rate,
        "fee_review_confirmed": bool((fees := load_fee_schedule(runtime)) and fees.source_kind == "manual_account_document"),
        "fee_basis_accepted": fees is not None and fees.source_kind != "broker_observed_estimate",
        "fee_basis_usable_for_review": fees is not None,
        "fee_estimate_source": fees.source_kind if fees else "unverified_planning_assumption",
        "config_source": str(runtime.app_dir / "config.operating.json"),
        "settings_source": str(runtime.app_dir / "trading_config.json"),
        "account": account, "position_count": held, "open_order_count": pending,
        "binding": asdict(binding), "blockers": [value for value in blockers],
        "entry_blockers": entry_blockers,
        "confirmation_phrase": LIVE_SESSION_CONFIRMATION,
        "real_fill_validation": "not_performed",
    }
    from .holding_exit_policy import EXIT_POLICY
    conditions["holding_exit_policy"] = {**asdict(EXIT_POLICY),
        "entry_day_normal_exit": "observe",
        "normal_exit": "decline_and_technical_exits_confirm_on_two_consecutive_trading_dates_after_entry; reset_on_recovery",
        "profit_exit": "fixed/ATR/trailing profit exit with positive estimated net profit bypasses observation, including entry day",
        "emergency_exception": "fixed_stop_loss; existing account loss limits unchanged",
        "price_source": "timestamped KIS best bid; revalidated immediately before submission"}
    conditions["net_cost_policy"] = {
        "actual_fee_source": "KIS settled transaction/realized-charge observations; NASD/USD; 30 calendar days",
        "entry_evidence_max_age_hours": 48,
        "entry_rule": "block if earliest fixed/ATR target gross profit minus total estimated cost is <= 0",
        "target_is_forecast": False,
        "costs": "cent-rounded commission, observed foreign sell floor, full quoted spread, slippage; retain stricter approved risk-cost reserve",
        "risk": "recheck fixed-stop loss plus detailed costs against unchanged capital risk budget",
        "profit_rule": "actual matched paid buy charge where available plus estimated future exit costs; positive net required",
        "future_costs": "estimates; settled past charges do not establish tariff or guarantee future charges"}
    review_terms = {key: value for key, value in conditions.items()
                    if key not in {"account", "effective_limits", "position_count", "open_order_count", "entry_blockers"}}
    digest = hashlib.sha256(json.dumps(review_terms, sort_keys=True).encode()).hexdigest()
    return {**conditions, "review_digest": digest, "checked_at": checked.isoformat(),
            "account_checked_at": checked.isoformat(),
            "status": "ready_for_explicit_approval" if not blockers else "blocked",
            "approval_issued": False, "submitted_order": False}
