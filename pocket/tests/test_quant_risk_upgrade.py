"""Unit tests for the three-pillar cost, risk-cap, and universe upgrade."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import floor
from pathlib import Path

from nasdaq_auto_trader.ai_agent_lens.debate import verify_setup
from nasdaq_auto_trader.live_canary_policy import CANARY_POLICY
from nasdaq_auto_trader.models import AccountSnapshot, Bar, TradeDecision
from nasdaq_auto_trader.quant_risk.config import QuantRiskConfig
from nasdaq_auto_trader.quant_risk.cost_edge import evaluate_cost_edge, round_trip_cost_pct
from nasdaq_auto_trader.quant_risk.pipeline import (
    bull_bear_verdict,
    evaluate_entry_pipeline,
    filter_universe_for_verification,
)
from nasdaq_auto_trader.quant_risk.position_sizing import enforce_risk_cap, size_integer_position
from nasdaq_auto_trader.quant_risk.universe_filter import filter_top_candidates
from nasdaq_auto_trader.risk import RiskConfig, RiskManager
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig


ROOT = Path(__file__).resolve().parents[1]
START = datetime(2024, 1, 2, 21, 0, tzinfo=timezone.utc)


def _bar(symbol: str, index: int, close: float, volume: float = 2_000_000, width: float = 0.02) -> Bar:
    stamp = (START + timedelta(days=index)).isoformat()
    high = close * (1 + width)
    low = close * (1 - width)
    open_ = close * (1 - width / 4)
    high = max(high, open_, close)
    low = min(low, open_, close)
    return Bar(symbol, stamp, open_, high, low, close, volume)


def _series(symbol: str, n: int, start: float = 100.0, drift: float = 0.004, volume: float = 2_000_000, width: float = 0.02) -> list[Bar]:
    bars = []
    price = start
    for index in range(n):
        price *= 1 + drift
        bars.append(_bar(symbol, index, price, volume=volume, width=width))
    return bars


def test_round_trip_cost_matches_two_sided_commission_and_slippage() -> None:
    assert round_trip_cost_pct(0.0042, 0.001) == 0.0104


def test_cost_edge_requires_three_times_round_trip_and_positive_net() -> None:
    cfg = QuantRiskConfig(enabled=True)
    rich = _series("NVDA", 40, drift=0.01, width=0.03)
    decision = evaluate_cost_edge(
        rich, rich[-1].close, take_profit_pct=0.18, atr_take_profit_multiplier=5.0, config=cfg
    )
    assert decision.allowed
    assert decision.expected_move_pct >= 3.0 * decision.round_trip_cost_pct
    assert decision.net_expected_pct > 0

    flat = _series("FLAT", 40, drift=0.0, width=0.001)
    blocked = evaluate_cost_edge(
        flat, flat[-1].close, take_profit_pct=0.18, atr_take_profit_multiplier=5.0, config=cfg
    )
    assert not blocked.allowed
    assert blocked.reason == "cost_edge_below_min_multiple"


def test_cost_edge_uses_only_supplied_closed_bars() -> None:
    cfg = QuantRiskConfig(enabled=True)
    history = _series("AAPL", 40, width=0.025)
    first = evaluate_cost_edge(
        history, history[-1].close, take_profit_pct=0.18, atr_take_profit_multiplier=5.0, config=cfg
    )
    future = history + [_bar("AAPL", 40, history[-1].close * 1.5, volume=50_000_000, width=0.20)]
    leaked = evaluate_cost_edge(
        future, future[-1].close, take_profit_pct=0.18, atr_take_profit_multiplier=5.0, config=cfg
    )
    causal = evaluate_cost_edge(
        future[:-1], future[-2].close, take_profit_pct=0.18, atr_take_profit_multiplier=5.0, config=cfg
    )
    assert causal.atr_value == first.atr_value
    assert leaked.atr_value != first.atr_value
    assert causal.expected_move_pct == first.expected_move_pct


def test_risk_cap_never_exceeds_1_25_percent_and_floors_shares() -> None:
    cfg = QuantRiskConfig(enabled=True, risk_cap_pct=0.0125, max_position_weight=0.10)
    sized = size_integer_position(
        equity=10_000, cash=10_000, price=50.0, stop_distance=50.0 * 0.07, config=cfg
    )
    assert sized.allowed
    assert sized.quantity == floor(sized.quantity)
    assert sized.planned_loss_usd <= 10_000 * 0.0125 + 1e-9
    assert sized.quantity * 50.0 <= 10_000 * 0.10 + 1e-9


def test_one_share_that_breaches_risk_cap_is_rejected() -> None:
    cfg = QuantRiskConfig(enabled=True, risk_cap_pct=0.0125, max_position_weight=0.50)
    # $400 stock, 7% stop = $28 plus ~$4.16 cost > 1.25% of $500 = $6.25
    blocked = size_integer_position(
        equity=500, cash=500, price=400.0, stop_distance=28.0, config=cfg
    )
    assert not blocked.allowed
    assert blocked.reason == "risk_cap_one_share_exceeds"
    assert blocked.quantity == 0


def test_one_share_that_breaches_allocation_is_rejected() -> None:
    cfg = QuantRiskConfig(enabled=True, risk_cap_pct=0.015, max_position_weight=0.10)
    blocked = size_integer_position(
        equity=1_000, cash=1_000, price=150.0, stop_distance=1.0, config=cfg
    )
    assert not blocked.allowed
    assert blocked.reason == "risk_cap_one_share_exceeds_allocation"


def test_small_account_integer_floor_is_explicit() -> None:
    cfg = QuantRiskConfig(enabled=True, risk_cap_pct=0.0125, max_position_weight=0.35)
    tiny = size_integer_position(
        equity=135, cash=135, price=20.0, stop_distance=20.0 * 0.07, config=cfg
    )
    # 1.25% of 135 = 1.6875; one share risk = 1.4 + 0.208 = 1.608, so 1 share can pass
    assert tiny.quantity in {0, 1}
    if tiny.allowed:
        assert tiny.quantity == 1
        assert tiny.planned_loss_usd <= 135 * 0.0125 + 1e-9
    rich = size_integer_position(
        equity=10_000, cash=10_000, price=20.0, stop_distance=20.0 * 0.07, config=cfg
    )
    assert rich.allowed and rich.quantity >= 1


def test_enforce_risk_cap_never_upsizes() -> None:
    cfg = QuantRiskConfig(enabled=True)
    capped = enforce_risk_cap(
        quantity=3, equity=10_000, price=50.0, stop_distance=3.5, config=cfg
    )
    assert capped.allowed
    assert capped.quantity <= 3


def test_universe_filter_drops_flat_and_illiquid_and_keeps_top_k() -> None:
    cfg = QuantRiskConfig(enabled=True, top_k=2, min_adv_dollar=1_000_000)
    universe = {
        "LIQ1": _series("LIQ1", 30, volume=5_000_000, width=0.025),
        "LIQ2": _series("LIQ2", 30, volume=4_000_000, width=0.022),
        "LIQ3": _series("LIQ3", 30, volume=3_000_000, width=0.020),
        "FLAT": _series("FLAT", 30, volume=5_000_000, width=0.001, drift=0.0),
        "THIN": _series("THIN", 30, volume=100, width=0.025),
        "WILD": _series("WILD", 30, volume=5_000_000, width=0.12),
    }
    result = filter_top_candidates(universe, cfg)
    assert len(result.selected) == 2
    assert "FLAT" not in result.selected
    assert "THIN" not in result.selected
    assert "WILD" not in result.selected
    reasons = {item.symbol: item.reason for item in result.rejected}
    assert reasons["FLAT"] == "universe_atr_too_low"
    assert reasons["THIN"] == "universe_adv_too_low"
    assert reasons["WILD"] == "universe_atr_too_high"


def test_universe_metrics_are_causal_to_supplied_bars() -> None:
    cfg = QuantRiskConfig(enabled=True, top_k=3)
    base = {
        "AAA": _series("AAA", 30, volume=4_000_000, width=0.02),
        "BBB": _series("BBB", 30, volume=3_000_000, width=0.02),
    }
    first = filter_top_candidates(base, cfg)
    spiked = {
        "AAA": base["AAA"] + [_bar("AAA", 30, 400.0, volume=90_000_000, width=0.3)],
        "BBB": base["BBB"],
    }
    causal = filter_top_candidates({key: value[:-1] if key == "AAA" else value for key, value in spiked.items()}, cfg)
    leaked = filter_top_candidates(spiked, cfg)
    assert causal.selected == first.selected
    assert causal.as_of == first.as_of
    assert leaked.as_of != first.as_of


def test_upgrade_off_leaves_strategy_config_legacy_default() -> None:
    assert StrategyConfig().quant_risk_upgrade_enabled is False
    bars = _series("QQQ", 220, drift=0.003, width=0.015)
    decision = TechnicalStrategy(StrategyConfig(use_regime_filter=False, buy_score=1)).decide("QQQ", bars, None)
    assert "cost_edge_" not in ",".join(decision.reasons)
    assert "bull_bear_" not in ",".join(decision.reasons)


def test_bull_bear_runs_after_universe_screen_and_can_veto() -> None:
    strategy = replace(
        StrategyConfig(),
        quant_risk_upgrade_enabled=True,
        quant_risk_require_bull_bear=True,
        use_regime_filter=False,
        buy_score=1,
        take_profit_pct=0.18,
    )
    universe = {
        "TREND": _series("TREND", 220, drift=0.006, width=0.02, volume=5_000_000),
        "FLAT": _series("FLAT", 220, drift=0.0, width=0.001, volume=5_000_000),
    }
    screen = filter_universe_for_verification(universe, strategy)
    assert screen is not None
    assert "FLAT" not in screen.selected
    debate, reason = bull_bear_verdict(universe["TREND"])
    assert debate is not None or reason == "bull_bear_packet_unavailable"
    if debate is not None:
        # Existing verifier remains the source of the verdict.
        again = verify_setup(
            __import__("nasdaq_auto_trader.ai_agent_lens.packet", fromlist=["AiAgentLens"]).AiAgentLens().packets(universe["TREND"])[-1]
        )
        assert again.verdict == debate.verdict


def test_pipeline_core_etf_bypasses_new_filters() -> None:
    strategy = replace(StrategyConfig(), quant_risk_upgrade_enabled=True, etf_core_mode_enabled=True)
    bars = _series("SPYM", 40, width=0.01)
    decision = evaluate_entry_pipeline(
        symbol="SPYM",
        bars=bars,
        price=bars[-1].close,
        equity=10_000,
        cash=10_000,
        stop_distance=bars[-1].close * 0.07,
        strategy=strategy,
    )
    assert decision.allowed
    assert decision.reason == "etf_core_bypass"


def test_legacy_risk_manager_integer_path_still_floors() -> None:
    manager = RiskManager(
        RiskConfig(
            integer_quantity_enabled=True,
            max_position_pct=0.5,
            min_cash_buffer_pct=0.0,
            min_order_notional=0.0,
            risk_per_trade_pct=0.01,
            estimated_roundtrip_cost_pct=0.0104,
        )
    )
    order = manager.build_order(
        TradeDecision("AAPL", "buy", 8, 50.0, ["t"], 3.5),
        AccountSnapshot(10_000, 10_000, 10_000),
        None,
        50.0,
    )
    assert order is not None
    assert order.qty == floor(order.qty)


def test_live_canary_limits_are_untouched() -> None:
    assert CANARY_POLICY.quantity == 1
    assert CANARY_POLICY.maximum_round_trips == 3
    assert str(CANARY_POLICY.entry_limit_price_usd) == "19.50"
    source = (ROOT / "nasdaq_auto_trader" / "live_canary_policy.py").read_text(encoding="utf-8")
    assert "bounded-live-canary-v1" in source
    engine = (ROOT / "nasdaq_auto_trader" / "live_canary_execution.py").read_text(encoding="utf-8")
    assert "quant_risk" not in engine
