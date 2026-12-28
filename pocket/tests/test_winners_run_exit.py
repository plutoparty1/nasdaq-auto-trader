"""Profit exits must clear the unchanged stop before they can close a winner."""
from __future__ import annotations

from dataclasses import replace

from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_runtime import apply_settings_to_app_config
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.config_storage import settings_from_dict
from nasdaq_auto_trader.models import Bar, Position
from nasdaq_auto_trader.profit_exit import profit_exit_levels
from nasdaq_auto_trader.strategy import TechnicalStrategy


def _bars(price: float) -> list[Bar]:
    return [Bar("QQQ", f"2026-08-{index:02d}", price, price, price, price, 1_000) for index in range(1, 4)]


def _held(price: float, peak: float, entry: float = 100.0) -> Position:
    return Position("QQQ", 1, price, entry, peak)


def _live(**changes) -> TechnicalStrategy:
    mapped = apply_settings_to_app_config(AppConfig(), TradingSettings()).strategy
    # Isolate the winners-run profit floor from the separate chandelier overlay.
    return TechnicalStrategy(replace(mapped, sell_score=999, quant_risk_chandelier_exit_enabled=False, **changes))


def test_pocket_defaults_keep_the_stop_and_lift_the_profit_side() -> None:
    settings = TradingSettings()
    assert settings.stop_loss_rate == 3.0
    assert settings.take_profit_rate == 5.0
    assert settings.trailing_stop_activation_rate == 2.0
    assert settings.trailing_stop_rate == 1.0
    assert settings.winners_run_enabled is True
    levels = profit_exit_levels(_live().config)
    # 3% stop. Trail arms at 2R (6%). A 1% give-back still leaves more than 1R.
    # The hard target is 3R (9%), above the stored 5% cap.
    assert levels.winners_run_applied is True
    assert levels.trailing_activation_pct == 0.06
    assert levels.take_profit_pct == 0.09
    assert levels.trailing_pct == 0.01
    assert (1.06 * 0.99 - 1) > 0.03


def test_saved_config_without_the_new_key_still_lets_winners_run() -> None:
    loaded = settings_from_dict({"stop_loss_rate": 3, "take_profit_rate": 5,
                                 "trailing_stop_activation_rate": 2, "trailing_stop_rate": 1})
    assert loaded.winners_run_enabled is True
    assert loaded.stop_loss_rate == 3


def test_one_percent_retrace_no_longer_closes_the_trade() -> None:
    # The old 2% arm / 1% trail sold this position. The stop is untouched.
    decision = _live().decide("QQQ", _bars(101.5), _held(101.5, 103))
    assert decision.action == "hold"
    assert "trailing_profit_protection" not in decision.reasons
    assert "fixed_take_profit" not in decision.reasons


def test_trail_arms_only_after_the_winner_has_room_to_run() -> None:
    decision = _live().decide("QQQ", _bars(104.9), _held(104.9, 106))
    assert decision.reasons == ["trailing_profit_protection"]
    assert decision.latest_price == 104.9


def test_hard_target_is_three_times_the_stop() -> None:
    decision = _live().decide("QQQ", _bars(109.5), _held(109.5, 109.5))
    assert decision.reasons == ["fixed_take_profit"]


def test_stop_loss_distance_is_unchanged() -> None:
    decision = _live().decide("QQQ", _bars(97), _held(97, 100))
    assert decision.reasons == ["fixed_stop_loss"]
    # A deep give-back after a real run still hits the same stop first.
    stopped = _live().decide("QQQ", _bars(97), _held(97, 112))
    assert stopped.reasons == ["fixed_stop_loss"]


def test_flag_off_restores_the_one_percent_trail() -> None:
    decision = _live(winners_run_enabled=False).decide("QQQ", _bars(101.5), _held(101.5, 103))
    assert decision.reasons == ["trailing_profit_protection"]


def test_tight_atr_target_cannot_undercut_the_reward_floor() -> None:
    bars = []
    for index in range(20):
        close = 100.0 + (0.02 if index % 2 else 0.0)
        bars.append(Bar("QQQ", f"2026-07-{index:02d}", close, close + 0.01, close - 0.01, close, 1_000))
    # Mark is +4%, inside the old 5% cap and above a few cents of ATR, but short of 9%.
    held = _held(104.0, 104.0)
    assert _live().protective_exit("QQQ", bars, held) is None
    legacy = _live(winners_run_enabled=False, atr_take_profit_multiplier=1, atr_stop_multiplier=0)
    assert legacy.protective_exit("QQQ", bars, held).reasons == ["atr_take_profit"]
