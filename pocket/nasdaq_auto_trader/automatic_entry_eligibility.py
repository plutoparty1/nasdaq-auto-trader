from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, assert_never

from .ai_quant_lab.types import JsonObject
from .automatic_risk import AutomaticRiskLimits, CycleReservationLedger
from .brokers.common import BrokerRequestError
from .config import AppConfig
from .config_manager import (
    TradingSessionState,
    TradingSettings,
    validate_order_against_settings,
)
from .daily_buy_objective import daily_minimum_decision
from .entry_pricing import price_entry_decision
from .etf_core_mode import buy_gate, core_risk_limits, is_core_entry
from .overseas_etp import overseas_etp_buy_blocked, overseas_etp_buys_allowed
from .quant_risk.account_tier import (
    is_small_tier_equity,
    is_small_tier_etf,
    low_turnover_buy_order,
    low_turnover_etf_entry,
)
from .models import AccountSnapshot, Bar, Position
from .risk import RiskManager, RiskConfig
from .strategy import TechnicalStrategy

_DEFERRED_SETTINGS_BLOCKS: Final = frozenset({
    "sell_only_mode",
    "max_daily_buy_count_reached",
    "max_daily_loss_reached",
    "daily_loss_state_unavailable",
    "cooldown_active",
    "market_open_wait_active",
    "market_close_stop_active",
    "buy_confirmation_required",
})
_DEFERRED_LEARNED_BLOCKS: Final = frozenset({
    "learned_daily_order_limit_reached",
    "learned_daily_loss_state_unavailable",
    "learned_daily_loss_limit_reached",
    "learned_exposure_state_unavailable",
})


@dataclass(frozen=True, slots=True)
class EntryEligibilityResult:
    eligible_symbols: frozenset[str]
    warnings: tuple[str, ...]
    daily_loss_breached: bool


@dataclass(frozen=True, slots=True)
class EntryEligibilityContext:
    account: AccountSnapshot
    positions: Mapping[str, Position]
    settings: TradingSettings | None = None
    session_state: TradingSessionState = field(default_factory=TradingSessionState)
    account_for_order: Callable[
        [AccountSnapshot, str, float], tuple[AccountSnapshot, JsonObject | None]
    ] | None = None
    daily_minimum_due: bool = False
    entry_prices: Mapping[str, float] = field(default_factory=dict)
    risk_factory: Callable[[RiskConfig], RiskManager] | None = None
    entry_quotes: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    cost_checker: Callable | None = None
    market_regime: Callable[[], bool | None] | None = None

    def evaluate(
        self,
        config: AppConfig,
        bars_by_symbol: Mapping[str, list[Bar]],
        risk_limits: AutomaticRiskLimits,
        now: datetime,
    ) -> EntryEligibilityResult:
        strategy = TechnicalStrategy(config.strategy, market_regime=self.market_regime)
        risk = self.risk_factory(config.risk) if self.risk_factory else RiskManager(config.risk)
        eligible: set[str] = set()
        warnings: list[str] = []
        daily_loss_breached = False
        for symbol, bars in bars_by_symbol.items():
            position = self.positions.get(symbol)
            decision = strategy.decide(symbol, bars, position)
            decision = daily_minimum_decision(
                strategy, decision, bars, position, due=self.daily_minimum_due,
            )
            decision = price_entry_decision(
                decision, self.entry_prices.get(symbol), config.strategy.stop_loss_pct,
                bars=bars, strategy_config=config.strategy,
            )
            match decision.action:
                case "hold" | "sell":
                    warnings.append(
                        f"entry_technical_{decision.action}:{symbol}:"
                        + ",".join(decision.reasons)
                    )
                case "buy":
                    if overseas_etp_buy_blocked(config.strategy, symbol):
                        warnings.append(f"overseas_etp_buy_excluded:{symbol}")
                        continue
                    if (
                        overseas_etp_buys_allowed(config.strategy)
                        and is_small_tier_equity(config.strategy, self.account.equity)
                        and not is_small_tier_etf(config.strategy, symbol)
                    ):
                        warnings.append(f"entry_small_tier_etf_only:{symbol}")
                        continue
                    core_entry = is_core_entry(config.strategy, symbol, decision) or low_turnover_etf_entry(
                        config.strategy, symbol, decision
                    )

                    def size(snapshot: AccountSnapshot):
                        if core_entry:
                            return low_turnover_buy_order(config.strategy, decision, snapshot, position)
                        return risk.build_order(decision, snapshot, position, decision.latest_price)

                    if size(self.account) is None:
                        warnings.append(f"entry_risk_capacity:{symbol}")
                        continue
                    account = self.account
                    if self.account_for_order is not None:
                        try:
                            account, _ = self.account_for_order(
                                account, symbol, decision.latest_price,
                            )
                        except (BrokerRequestError, OSError):
                            warnings.append(f"entry_buying_power_unavailable:{symbol}")
                            continue
                    order = size(account)
                    if order is None:
                        warnings.append(f"entry_risk_capacity:{symbol}")
                        continue
                    if (
                        not core_entry
                        and getattr(config.strategy, "quant_risk_upgrade_enabled", False)
                    ):
                        from nasdaq_auto_trader.quant_risk.pipeline import config_from_strategy
                        from nasdaq_auto_trader.quant_risk.position_sizing import enforce_risk_cap
                        stop = decision.risk_per_share or (
                            decision.latest_price * config.strategy.stop_loss_pct
                        )
                        capped = enforce_risk_cap(
                            quantity=int(order.qty or 0),
                            equity=account.equity,
                            price=decision.latest_price,
                            stop_distance=stop,
                            config=config_from_strategy(config.strategy),
                            max_position_weight=min(
                                config.risk.max_position_pct,
                                config.strategy.quant_risk_max_position_weight,
                            ),
                        )
                        if not capped.allowed:
                            warnings.append(f"entry_risk_cap:{symbol}:{capped.reason}")
                            continue
                        if capped.quantity < int(order.qty or 0):
                            order = replace(order, qty=float(capped.quantity))
                    order, core_reason = buy_gate(
                        config.strategy, symbol, order, decision.latest_price,
                        min(account.cash, account.buying_power), position, None,
                    )
                    if core_reason or order is None:
                        warnings.append(f"entry_etf_core:{symbol}:{core_reason}")
                        continue
                    if self.cost_checker is not None and not core_entry:
                        reason = self.cost_checker(decision, bars, order, account, self.entry_quotes.get(symbol))
                        if reason:
                            warnings.append(f"entry_cost:{symbol}:{reason}")
                            continue
                    session = replace(self.session_state)
                    session.observe_account(account, now)
                    if self.settings is not None:
                        blocked = validate_order_against_settings(
                            order, account, position, self.settings, session,
                            now, config.mode,
                        )
                        daily_loss_breached |= session.daily_loss_breached
                        if blocked is not None:
                            warnings.append(
                                f"entry_settings:{symbol}:{blocked['reason']}",
                            )
                            if blocked["reason"] in _DEFERRED_SETTINGS_BLOCKS:
                                eligible.add(symbol)
                            continue
                    _, reason = CycleReservationLedger().apply_limits(
                        order, decision, decision.latest_price, self.account,
                        dict(self.positions), core_risk_limits(risk_limits) if core_entry else risk_limits,
                        session.buy_count + session.sell_count,
                        session.starting_equity,
                        integer_quantity_enabled=config.risk.integer_quantity_enabled,
                        estimated_roundtrip_cost_pct=config.risk.estimated_roundtrip_cost_pct,
                        estimated_roundtrip_minimum_cost_usd=config.risk.estimated_roundtrip_minimum_cost_usd,
                        estimated_sell_tax_pct=config.risk.estimated_sell_tax_pct,
                    )
                    if reason:
                        warnings.append(f"entry_learned_risk:{symbol}:{reason}")
                        if reason in _DEFERRED_LEARNED_BLOCKS:
                            eligible.add(symbol)
                        continue
                    eligible.add(symbol)
                case unreachable:
                    assert_never(unreachable)
        return EntryEligibilityResult(
            frozenset(eligible), tuple(warnings), daily_loss_breached,
        )
