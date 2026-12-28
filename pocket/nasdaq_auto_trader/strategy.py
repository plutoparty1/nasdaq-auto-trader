"""Rule-based strategy that combines classical quant trading signals."""

from __future__ import annotations

from math import isfinite

from .indicators import (
    atr,
    average_volume,
    bollinger_bands,
    donchian_channel,
    ema,
    macd,
    rate_of_change,
    rsi,
    sma,
    stochastic_oscillator,
)
from .etf_core_mode import core_decision, core_protective_exit, holds_without_tight_stops
from .quant_risk.account_tier import (
    chandelier_exits_enabled,
    holds_small_tier_etf,
    small_tier_decision,
    small_tier_protective_exit,
)
from .quant_risk.atr_trail import chandelier_exit_hit, chandelier_stop_from_bars
from .models import Bar, Position, TradeDecision
from .phase1_guard import RegimeProvider, entry_block_reason, exit_reason
from .profit_exit import profit_exit_levels
from .strategy_config import StrategyConfig
from .strategy_stop_risk import planned_stop_distance


class TechnicalStrategy:
    """Blend trend, momentum, mean-reversion, breakout, and volatility rules."""

    def __init__(self, config: StrategyConfig | None = None,
                 market_regime: RegimeProvider | None = None) -> None:
        self.config = config or StrategyConfig()
        self.market_regime = market_regime

    def decide(
        self,
        symbol: str,
        bars: list[Bar],
        position: Position | None,
    ) -> TradeDecision:
        """Return the next action for one symbol from trailing OHLCV bars."""

        if position is not None:
            stop_decision = self._position_guard(symbol, bars, position)
            if stop_decision is not None:
                return stop_decision
        if not bars:
            return TradeDecision(symbol, "hold", 0, 0, ["no_data"])

        closes = [bar.close for bar in bars]
        latest_price = closes[-1]
        if not isfinite(latest_price) or latest_price <= 0:
            return TradeDecision(symbol, "hold", 0, 0, ["invalid_price"])

        core = core_decision(self.config, symbol, latest_price, position)
        if core is not None:
            return core
        small = small_tier_decision(self.config, symbol, latest_price, position)
        if small is not None:
            return small

        minimum_bars = self._minimum_bars()
        if len(bars) < minimum_bars:
            return TradeDecision(symbol, "hold", 0, latest_price, ["not_enough_data"])

        buy_score, buy_reasons = self._buy_score(closes, bars, latest_price)
        sell_score, sell_reasons = self._sell_score(closes, bars, latest_price)

        if (self.blocks_conflicting_entry() and position is None and buy_score >= self.config.buy_score
                and sell_score >= self.config.sell_score):
            return TradeDecision(
                symbol, "hold", buy_score, latest_price,
                [*buy_reasons, "conflicting_entry_exit_signal"],
            )

        if position is None and buy_score >= self.config.buy_score:
            blocked = entry_block_reason(self.config, bars, latest_price, self.market_regime)
            if blocked is not None:
                return TradeDecision(symbol, "hold", buy_score, latest_price, [*buy_reasons, blocked])
            if getattr(self.config, "quant_risk_upgrade_enabled", False):
                from .etf_core_mode import is_core_symbol
                from .quant_risk.cost_edge import evaluate_cost_edge
                from .quant_risk.pipeline import bull_bear_verdict, config_from_strategy
                if not is_core_symbol(self.config, symbol):
                    cfg = config_from_strategy(self.config)
                    if cfg.require_bull_bear:
                        _, lens_reason = bull_bear_verdict(bars)
                        if lens_reason:
                            return TradeDecision(
                                symbol, "hold", buy_score, latest_price, [*buy_reasons, lens_reason],
                            )
                    take_profit_pct = self.config.take_profit_pct
                    if chandelier_exits_enabled(self.config):
                        # Winners are no longer capped by the tight stored target.
                        take_profit_pct = max(take_profit_pct, 1.0)
                    edge = evaluate_cost_edge(
                        bars, latest_price,
                        take_profit_pct=take_profit_pct,
                        atr_take_profit_multiplier=self.config.atr_take_profit_multiplier,
                        config=cfg,
                    )
                    if not edge.allowed:
                        return TradeDecision(
                            symbol, "hold", buy_score, latest_price, [*buy_reasons, edge.reason],
                        )
            return TradeDecision(
                symbol,
                "buy",
                buy_score,
                latest_price,
                buy_reasons,
                self._risk_per_share(bars, latest_price),
            )

        if position is not None and sell_score >= self.config.sell_score:
            if chandelier_exits_enabled(self.config):
                return TradeDecision(symbol, "hold", sell_score, latest_price, [*sell_reasons, "chandelier_hold_winner"])
            return TradeDecision(symbol, "sell", sell_score, latest_price, sell_reasons)

        reasons = buy_reasons if position is None else sell_reasons
        score = buy_score if position is None else sell_score
        return TradeDecision(symbol, "hold", score, latest_price, reasons or ["no_signal"])

    def blocks_conflicting_entry(self) -> bool:
        return True

    def _minimum_bars(self) -> int:
        """Return the lookback needed before all enabled signals are valid."""

        lookbacks = [
            self.config.sma_slow,
            self.config.ema_slow,
            self.config.rsi_period + 1,
            self.config.macd_slow + self.config.macd_signal,
            self.config.bollinger_period,
            self.config.momentum_period + 1,
            self.config.donchian_period + 1,
            self.config.stochastic_period,
            self.config.volume_period + 1,
            self.config.atr_period + 1,
        ]
        if self.config.use_regime_filter:
            lookbacks.append(self.config.long_sma)
        return max(lookbacks)

    def protective_exit(
        self,
        symbol: str,
        bars: list[Bar],
        position: Position | None,
    ) -> TradeDecision | None:
        if position is None:
            return None
        return self._position_guard(symbol, bars, position)

    def _position_guard(
        self,
        symbol: str,
        bars: list[Bar],
        position: Position,
    ) -> TradeDecision | None:
        """Apply hard fixed and ATR-based protective exits first."""

        latest_price = bars[-1].close if bars else 0.0
        if position.qty > 0 and position.market_value > 0:
            latest_price = position.market_value / position.qty
        entry = position.avg_entry_price
        if not isfinite(latest_price) or latest_price <= 0:
            return TradeDecision(symbol, "hold", 0, 0, ["invalid_price"])
        if not isfinite(entry) or entry <= 0:
            return TradeDecision(symbol, "hold", 0, latest_price, ["invalid_entry_price"])
        if holds_without_tight_stops(self.config, symbol):
            return core_protective_exit(self.config, symbol, position, latest_price)
        if holds_small_tier_etf(self.config, symbol):
            return small_tier_protective_exit(self.config, symbol, position, latest_price)
        levels = profit_exit_levels(self.config)
        if latest_price <= entry * (1 - self.config.stop_loss_pct):
            return TradeDecision(symbol, "sell", 99, latest_price, ["fixed_stop_loss"])
        if chandelier_exits_enabled(self.config):
            stop = chandelier_stop_from_bars(
                bars,
                position,
                stop_loss_pct=self.config.stop_loss_pct,
                atr_period=int(getattr(self.config, "quant_risk_chandelier_atr_period", 14)),
                k=float(getattr(self.config, "quant_risk_chandelier_k", 3.0)),
            )
            if chandelier_exit_hit(latest_price, stop):
                return TradeDecision(symbol, "sell", 97, latest_price, ["chandelier_atr_trail"])
            return None
        if latest_price >= entry * (1 + levels.take_profit_pct):
            return TradeDecision(symbol, "sell", 90, latest_price, ["fixed_take_profit"])

        high_water = position.high_water_price
        if (
            self.config.trailing_stop_enabled
            and levels.trailing_activation_pct > 0
            and levels.trailing_pct > 0
            and high_water is not None
            and high_water
            >= entry * (1 + levels.trailing_activation_pct)
            and isfinite(high_water)
            and (self.config.corrected_exits or entry < latest_price)
            and latest_price <= high_water * (1 - levels.trailing_pct)
        ):
            return TradeDecision(
                symbol,
                "sell",
                88,
                latest_price,
                ["trailing_profit_protection"],
            )

        phase1_reason = exit_reason(self.config, bars, position, latest_price)
        if phase1_reason is not None:
            return TradeDecision(symbol, "sell", 97, latest_price, [phase1_reason])

        if len(bars) >= self.config.atr_period + 1:
            atr_value = atr(bars, self.config.atr_period)
            if self._requires_valid_atr() and (not isfinite(atr_value) or atr_value <= 0):
                return None
            if (self._atr_threshold_enabled(self.config.atr_stop_multiplier)
                    and latest_price <= entry - max(atr_value * self.config.atr_stop_multiplier,
                                                   entry * self.config.atr_stop_floor_pct)):
                return TradeDecision(symbol, "sell", 98, latest_price, ["atr_stop_loss"])
            atr_take_distance = max(atr_value * self.config.atr_take_profit_multiplier,
                                    entry * self.config.atr_take_profit_floor_pct)
            if levels.winners_run_applied:
                atr_take_distance = max(atr_take_distance, entry * levels.take_profit_pct)
            if (self._atr_threshold_enabled(self.config.atr_take_profit_multiplier)
                    and latest_price >= entry + atr_take_distance):
                return TradeDecision(symbol, "sell", 89, latest_price, ["atr_take_profit"])
        return None

    def _requires_valid_atr(self) -> bool:
        return True

    def _atr_threshold_enabled(self, multiplier: float) -> bool:
        return not self._requires_valid_atr() or (isfinite(multiplier) and multiplier > 0)

    def _buy_score(
        self,
        closes: list[float],
        bars: list[Bar],
        latest_price: float,
    ) -> tuple[int, list[str]]:
        """Compute the long-entry score from independent classical signals."""

        score = 0
        reasons: list[str] = []

        if self.config.use_regime_filter:
            long_average = sma(closes, self.config.long_sma)
            if latest_price <= long_average:
                return 0, ["below_long_regime"]
            score += 2
            reasons.append("long_regime_up")

        if self.config.buy_trigger_enabled and len(closes) >= 2:
            prior_close = closes[-2]
            drop_trigger = prior_close * (1 - self.config.buy_drop_rate / 100)
            if latest_price <= drop_trigger:
                score += 2
                reasons.append("drop_trigger")

        if self.config.buy_ma_enabled:
            if sma(closes, self.config.sma_fast) > sma(closes, self.config.sma_slow):
                if latest_price > sma(closes, self.config.sma_slow):
                    score += 2
                    reasons.append("sma_trend")

            if ema(closes, self.config.ema_fast) > ema(closes, self.config.ema_slow):
                score += 1
                reasons.append("ema_trend")

        macd_line, signal_line, histogram = macd(
            closes,
            self.config.macd_fast,
            self.config.macd_slow,
            self.config.macd_signal,
        )
        if macd_line > signal_line and histogram > 0:
            score += 1
            reasons.append("macd_positive")

        rsi_value = rsi(closes, self.config.rsi_period)
        if rsi_value <= self.config.rsi_oversold:
            score += 2
            reasons.append("rsi_oversold")
        if 45 <= rsi_value <= self.config.rsi_overbought:
            score += 1
            reasons.append("rsi_trend")

        lower, _middle, _upper = bollinger_bands(closes, self.config.bollinger_period)
        if latest_price <= lower and rsi_value <= 45:
            score += 2
            reasons.append("bollinger_rsi_reversion")

        if rate_of_change(closes, self.config.momentum_period) > 0:
            score += 1
            reasons.append("momentum_positive")

        _prior_low, prior_high = donchian_channel(
            closes[:-1],
            self.config.donchian_period,
        )
        if latest_price > prior_high:
            score += 2
            reasons.append("donchian_breakout")

        stochastic_value = stochastic_oscillator(bars, self.config.stochastic_period)
        if stochastic_value <= self.config.stochastic_oversold and rsi_value <= 45:
            score += 1
            reasons.append("stochastic_reversion")

        if bars[-1].volume > average_volume(bars[:-1], self.config.volume_period):
            score += 1
            reasons.append("volume_confirmation")

        return score, reasons

    def _sell_score(
        self,
        closes: list[float],
        bars: list[Bar],
        latest_price: float,
    ) -> tuple[int, list[str]]:
        """Compute the exit score from trend failure and overextension signals."""

        score = 0
        reasons: list[str] = []

        if self.config.use_regime_filter:
            long_average = sma(closes, self.config.long_sma)
            if latest_price < long_average:
                score += 2
                reasons.append("below_long_regime")

        if sma(closes, self.config.sma_fast) < sma(closes, self.config.sma_slow):
            if latest_price < sma(closes, self.config.sma_slow):
                score += 2
                reasons.append("sma_downtrend")

        if ema(closes, self.config.ema_fast) < ema(closes, self.config.ema_slow):
            score += 1
            reasons.append("ema_downtrend")

        macd_line, signal_line, histogram = macd(
            closes,
            self.config.macd_fast,
            self.config.macd_slow,
            self.config.macd_signal,
        )
        if macd_line < signal_line and histogram < 0:
            score += 1
            reasons.append("macd_negative")

        rsi_value = rsi(closes, self.config.rsi_period)
        if rsi_value >= self.config.rsi_overbought:
            score += 1
            reasons.append("rsi_overbought")

        _lower, _middle, upper = bollinger_bands(closes, self.config.bollinger_period)
        if latest_price >= upper and rsi_value >= self.config.rsi_overbought:
            score += 2
            reasons.append("bollinger_overextension")

        if rate_of_change(closes, self.config.momentum_period) < 0:
            score += 1
            reasons.append("momentum_negative")

        prior_low, _prior_high = donchian_channel(
            closes[:-1],
            self.config.donchian_period,
        )
        if latest_price < prior_low:
            score += 2
            reasons.append("donchian_breakdown")

        stochastic_value = stochastic_oscillator(bars, self.config.stochastic_period)
        if stochastic_value >= self.config.stochastic_overbought:
            score += 1
            reasons.append("stochastic_overbought")

        return score, reasons

    def _risk_per_share(self, bars: list[Bar], latest_price: float) -> float | None:
        """Size to the fixed stop; adaptive ATR may only shorten actual exposure."""
        return planned_stop_distance(self.config, bars, latest_price)
