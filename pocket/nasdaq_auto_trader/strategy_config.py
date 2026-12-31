from __future__ import annotations

from dataclasses import dataclass

from .cost_model import DEFAULT_SLIPPAGE_RATE, KIS_US_ONLINE_COMMISSION_RATE, US_SEC_SELL_FEE_RATE


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    sma_fast: int = 20
    sma_slow: int = 50
    ema_fast: int = 12
    ema_slow: int = 26
    rsi_period: int = 14
    rsi_oversold: float = 30
    rsi_overbought: float = 70
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    bollinger_period: int = 20
    long_sma: int = 200
    momentum_period: int = 63
    donchian_period: int = 55
    stochastic_period: int = 14
    stochastic_oversold: float = 20
    stochastic_overbought: float = 80
    volume_period: int = 20
    atr_period: int = 14
    atr_stop_multiplier: float = 3.0
    atr_take_profit_multiplier: float = 5.0
    buy_score: int = 5
    sell_score: int = 4
    stop_loss_pct: float = 0.07
    take_profit_pct: float = 0.18
    use_regime_filter: bool = True
    buy_trigger_enabled: bool = False
    buy_drop_rate: float = 0.0
    buy_ma_enabled: bool = True
    trailing_stop_enabled: bool = True
    trailing_stop_activation_pct: float = 0.02
    trailing_stop_pct: float = 0.01
    time_based_sell_enabled: bool = False
    max_holding_minutes: int = 180
    corrected_exits: bool = False
    atr_stop_floor_pct: float = 0.0
    atr_take_profit_floor_pct: float = 0.0
    # Phase 1 loss containment (opt-in; off keeps legacy behaviour unchanged).
    phase1_guard_enabled: bool = False
    phase1_regime_symbol: str = "QQQ"
    phase1_regime_sma: int = 200
    phase1_roundtrip_cost_pct: float = 0.009
    phase1_min_move_cost_multiple: float = 3.0
    phase1_atr_stop_multiplier: float = 2.0
    phase1_atr_trail_multiplier: float = 3.0
    phase1_surge_window: int = 20
    phase1_max_daily_surge_pct: float = 0.15
    phase1_max_holding_days: int = 28
    phase1_market_open_wait_minutes: int = 30
    # Low-turnover ETF core mode (opt-in; off keeps legacy behaviour unchanged).
    etf_core_mode_enabled: bool = False
    etf_core_symbols: tuple[str, ...] = ("SPYM",)
    etf_core_fee_rate: float = KIS_US_ONLINE_COMMISSION_RATE
    etf_core_max_orders_per_month: int = 2
    etf_core_hold_without_tight_stops: bool = True
    etf_core_catastrophe_stop_pct: float = 0.25
    etf_core_reentry_cooldown_days: int = 30
    etf_core_cash_buffer_pct: float = 0.02
    # Profit-side floor. Off keeps the stored take-profit and trailing rates.
    # On, a winner must clear at least min_reward_r stops, the trail arms at
    # trail_arm_r stops (and only once a full trail give-back still leaves the
    # minimum), and the hard target is at least take_profit_r stops.
    winners_run_enabled: bool = False
    min_reward_r: float = 1.0
    trail_arm_r: float = 2.0
    take_profit_r: float = 3.0
    # Three-pillar cost, risk-cap, and universe upgrade. Off keeps legacy
    # StrategyConfig() tests unchanged. Pocket TradingSettings turns it on.
    quant_risk_upgrade_enabled: bool = False
    quant_risk_commission_rate: float = KIS_US_ONLINE_COMMISSION_RATE
    quant_risk_slippage_rate: float = DEFAULT_SLIPPAGE_RATE
    quant_risk_sec_sell_fee_rate: float = US_SEC_SELL_FEE_RATE
    quant_risk_min_cost_multiple: float = 3.0
    quant_risk_cap_pct: float = 0.0125
    quant_risk_max_position_weight: float = 0.10
    quant_risk_top_k: int = 8
    quant_risk_min_adv_dollar: float = 1_000_000.0
    quant_risk_min_relative_volume: float = 0.80
    quant_risk_min_atr_pct: float = 0.012
    quant_risk_max_atr_pct: float = 0.070
    quant_risk_require_bull_bear: bool = True
    # Let-winners-run chandelier exits. Off keeps StrategyConfig() legacy tests.
    # Pocket TradingSettings turns this on together with the quant-risk upgrade.
    quant_risk_chandelier_exit_enabled: bool = False
    quant_risk_chandelier_atr_period: int = 14
    quant_risk_chandelier_k: float = 3.0
    # Small-account ETF tier. Off keeps StrategyConfig() legacy tests.
    quant_risk_small_account_tier_enabled: bool = False
    quant_risk_small_account_equity_usd: float = 2000.0
    quant_risk_small_tier_symbols: tuple[str, ...] = ("SCHB", "SCHG", "SCHD", "SPYM", "XLF", "XLE")
    # Optional causal QQQ SMA200 gate. Default off: it did not improve OOS
    # expectancy on the PR #18 book. Kept configurable and tested for causality.
    quant_risk_market_regime_enabled: bool = False
    quant_risk_regime_sma: int = 200
    # Overseas ETP/ETF automatic buys. Default off until the KIS account is
    # approved for overseas ETP trading. Flip to true only after approval.
    allow_overseas_etp_buys: bool = False
