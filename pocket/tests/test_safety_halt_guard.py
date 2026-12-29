from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.safety_halt_guard import (
    SafetyHaltConfig,
    SafetyHaltGuard,
    cancel_open_buy_orders,
    check_daily_bars_freshness,
    check_post_fill_deviation,
    check_pre_submit_buy_price,
    check_quote_freshness,
    consent_expiry_alerts,
)
from nasdaq_auto_trader.trading_activity_health import trading_activity_summary

UTC = timezone.utc


@dataclass
class FakeOpenOrder:
    order_id: str
    symbol: str
    side: str
    quantity: float = 1.0


class FakeBroker:
    def __init__(self, open_orders: list[FakeOpenOrder] | None = None) -> None:
        self.open_orders = list(open_orders or [])
        self.cancelled: list[str] = []

    def list_open_orders(self) -> list[FakeOpenOrder]:
        return list(self.open_orders)

    def cancel_order(self, order: FakeOpenOrder) -> None:
        self.cancelled.append(order.order_id)
        self.open_orders = [o for o in self.open_orders if o.order_id != order.order_id]


def test_unified_daily_loss_default_is_2_pct() -> None:
    assert TradingSettings().max_daily_loss_rate == 2.0


def test_daily_loss_2pct_threshold_cashflows_persistence_and_next_day_resume(tmp_path: Path) -> None:
    p = tmp_path / "safety-halt-guard.json"
    broker = FakeBroker([
        FakeOpenOrder("buy-1", "SCHB", "buy"),
        FakeOpenOrder("sell-stop-1", "SCHB", "sell"),
    ])
    guard = SafetyHaltGuard(p)
    day1 = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)  # 10:00 ET regular session
    guard.set_session_baseline(134.0, day1)

    # -$2.67 (< 2% of $134 = $2.68) passes
    assert guard.evaluate_daily_loss(131.33, day1, broker=broker) == ""
    assert guard.order_block_reason("buy", "SCHB", day1) == ""

    # External withdrawal of -$10 does NOT false-trigger when adjusted
    assert guard.evaluate_daily_loss(123.50, day1, external_net_flows=-10.0, broker=broker) == ""

    # -$2.68 (>= 2% of $134) triggers halt, cancels ONLY open BUY, keeps protective SELL
    assert guard.evaluate_daily_loss(131.32, day1, broker=broker) == "daily_loss_limit"
    assert broker.cancelled == ["buy-1"]
    assert [o.order_id for o in broker.open_orders] == ["sell-stop-1"]

    # Price recovery AND process restart still keep day1 halted for buys
    restarted = SafetyHaltGuard(p)
    assert restarted.evaluate_daily_loss(135.00, day1) == "daily_loss_limit"
    assert restarted.order_block_reason("buy", "SCHB", day1) == "daily_loss_limit"
    # Protective stop-loss sell is NEVER blocked
    assert restarted.order_block_reason("sell", "SCHB", day1) == ""

    # Next US trading session resumes automatically
    day2 = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
    assert restarted.order_block_reason("buy", "SCHB", day2) == ""


def test_three_consecutive_losses_dedupes_partials_and_resets_next_session(tmp_path: Path) -> None:
    guard = SafetyHaltGuard(tmp_path / "guard.json")
    day1 = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    # Partial fills with same trade_id are not double-counted
    assert guard.record_closed_trade("t1", -0.50, day1) == ""
    assert guard.record_closed_trade("t1", -0.50, day1) == ""
    # Break-even (0) keeps streak
    assert guard.record_closed_trade("t2", 0.0, day1) == ""
    # Win resets streak
    assert guard.record_closed_trade("t3", 0.25, day1) == ""
    assert guard.record_closed_trade("t4", -0.10, day1) == ""
    assert guard.record_closed_trade("t5", -0.20, day1) == ""
    assert guard.record_closed_trade("t6", -0.30, day1) == "consecutive_loss_limit"
    assert guard.order_block_reason("buy", "SCHB", day1) == "consecutive_loss_limit"
    assert guard.order_block_reason("sell", "SCHB", day1) == ""

    # Next regular session auto-resets counter & resumes
    day2 = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
    assert guard.order_block_reason("buy", "SCHB", day2) == ""


def test_quote_and_daily_bar_freshness_and_2x_recovery(tmp_path: Path) -> None:
    now = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)  # Tue 10:00 ET
    assert check_quote_freshness(now - timedelta(seconds=60), now) == ""
    assert check_quote_freshness(now - timedelta(seconds=61), now) == "market_data_quote_stale"
    assert check_quote_freshness(now + timedelta(seconds=6), now) == "market_data_quote_future_timestamp"
    assert check_quote_freshness(None, now) == "market_data_quote_missing"

    # Monday 2026-12-28 10:00 ET -> previous completed trading day is Thu 2026-12-24 (12/25 Christmas)
    mon_open = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    assert check_daily_bars_freshness(date(2026, 12, 24), mon_open) == ""
    assert check_daily_bars_freshness(date(2026, 12, 23), mon_open) == "market_data_daily_bar_stale"

    # Market closed -> no spurious daily bar stale alert
    closed = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)  # 05:00 ET
    assert check_daily_bars_freshness(date(2026, 12, 20), closed) == ""

    # 2 consecutive clean fetches required to recover
    guard = SafetyHaltGuard(tmp_path / "guard.json")
    assert guard.record_data_status("SCHB", "market_data_quote_stale", now) == "market_data_quote_stale"
    assert guard.order_block_reason("buy", "SCHB", now) == "market_data_quote_stale"
    assert guard.order_block_reason("sell", "SCHB", now) == ""
    assert guard.record_data_status("SCHB", "", now) == "market_data_quote_stale"
    assert guard.record_data_status("SCHB", "", now) == ""
    assert guard.order_block_reason("buy", "SCHB", now) == ""


def test_pre_submit_and_post_fill_deviation_and_buy_spread(tmp_path: Path) -> None:
    # Pre-submit: +0.50% passes, +0.51% blocked; spread >0.20% blocked
    assert check_pre_submit_buy_price(100.0, 100.40, 100.50) == ""
    assert check_pre_submit_buy_price(100.0, 100.45, 100.55) == "pre_submit_price_deviation"
    assert check_pre_submit_buy_price(100.0, 99.80, 100.10) == "buy_spread_too_wide"

    # Favorable fill (below planned) never blocks
    assert check_post_fill_deviation("buy", 100.0, 99.0, limit_price=100.0) == ""
    # Adverse fill > 0.5% vs original planned price blocks even if limit was raised
    assert check_post_fill_deviation("buy", 100.0, 100.60, limit_price=100.60) == "fill_price_deviation_exceeded"
    # Buy fill above limit price blocks
    assert check_post_fill_deviation("buy", 100.0, 100.20, limit_price=100.10) == "fill_limit_price_violated"

    guard = SafetyHaltGuard(tmp_path / "guard.json")
    now = datetime(2026, 12, 29, 15, 30, tzinfo=UTC)
    assert guard.record_fill_deviation("SCHB", "buy", 100.0, 100.60, now) == "fill_price_deviation_exceeded"
    assert guard.order_block_reason("buy", "SCHB", now) == "fill_price_deviation_exceeded"
    assert guard.order_block_reason("sell", "SCHB", now) == ""


def test_api_errors_and_daily_buy_attempt_limit_never_block_protective_sells(tmp_path: Path) -> None:
    guard = SafetyHaltGuard(tmp_path / "guard.json")
    now = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)

    # 1 query error -> skip cycle only; 3 consecutive -> halt; 2 clean -> recover
    assert guard.record_api_error(now) == "api_query_error_skip_cycle"
    assert guard.order_block_reason("buy", "SCHB", now) == ""
    assert guard.record_api_error(now) == "api_query_error_skip_cycle"
    assert guard.record_api_error(now) == "api_consecutive_errors"
    assert guard.order_block_reason("buy", "SCHB", now) == "api_consecutive_errors"
    assert guard.order_block_reason("sell", "SCHB", now) == ""

    guard.record_api_success(now)
    assert guard.order_block_reason("buy", "SCHB", now) == "api_consecutive_errors"
    guard.record_api_success(now)
    assert guard.order_block_reason("buy", "SCHB", now) == ""

    # 1 auth error -> immediate halt
    assert guard.record_api_error(now, auth_error=True) == "api_auth_error"
    assert guard.order_block_reason("buy", "SCHB", now) == "api_auth_error"
    assert guard.order_block_reason("sell", "SCHB", now) == ""
    guard.record_api_success(now, auth_recovered=True)
    assert guard.order_block_reason("buy", "SCHB", now) == ""

    # Max 2 buy attempts/day (including rejected attempts); 3rd blocked; protective sell still allowed
    guard.record_buy_attempt(now)
    assert guard.order_block_reason("buy", "SCHB", now) == ""
    guard.record_buy_attempt(now)
    assert guard.order_block_reason("buy", "SCHB", now) == "daily_buy_attempt_limit"
    assert guard.order_block_reason("sell", "SCHB", now) == ""


def test_corrupt_state_fails_closed_for_buys_only_and_consent_alerts_surface(tmp_path: Path) -> None:
    guard_path = tmp_path / "safety-halt-guard.json"
    guard_path.write_text("{corrupt json", encoding="utf-8")
    guard = SafetyHaltGuard(guard_path)
    now = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)
    assert guard.order_block_reason("buy", "SCHB", now) == "safety_halt_state_unreadable"
    # Even corrupt guard state never blocks protective stop-loss sells
    assert guard.order_block_reason("sell", "SCHB", now) == ""

    # Consent expiry alerts at 48h and 24h
    assert consent_expiry_alerts(now + timedelta(hours=50), now) == []
    a48 = consent_expiry_alerts(now + timedelta(hours=36), now)
    assert len(a48) == 1 and a48[0]["code"] == "consent_expiring_48h"
    a24 = consent_expiry_alerts(now + timedelta(hours=12), now)
    assert len(a24) == 1 and a24[0]["code"] == "consent_expiring_24h"
    aexp = consent_expiry_alerts(now - timedelta(minutes=1), now)
    assert len(aexp) == 1 and aexp[0]["code"] == "consent_expired"

    # trading_activity_summary surfaces both safety_halt and consent alerts
    summary = trading_activity_summary(
        None,
        None,
        automatic_enabled=True,
        now=now,
        safety_halt_path=guard_path,
        consent_expires_at=(now + timedelta(hours=20)).isoformat(),
    )
    codes = {a["code"] for a in summary["alerts"]}
    assert "safety_halt_active" in codes
    assert "consent_expiring_24h" in codes
