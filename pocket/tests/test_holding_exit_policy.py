from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.ai_quant_lab.audit_logger import AuditLogger
from nasdaq_auto_trader.automatic_order_guard import AutomaticOrderGuard
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSessionState, TradingSettings
from nasdaq_auto_trader.engine import TradingEngine
from nasdaq_auto_trader.exit_diagnostics import exit_diagnostics
from nasdaq_auto_trader.holding_exit_policy import EXIT_POLICY, ExitQuoteError, parse_exit_quote
from nasdaq_auto_trader.holding_exit_store import HoldingExitStore
from nasdaq_auto_trader.models import AccountSnapshot, Bar, Position, TradeDecision, OrderRequest
from nasdaq_auto_trader.strategy import TechnicalStrategy, StrategyConfig
from nasdaq_auto_trader.trading_session_store import TradingSessionStore

NOW = datetime(2026, 10, 20, 16, 27, 39, tzinfo=timezone.utc)
POSITION = Position("APAC", 1, 10.01, 10.30)


def quote(now=NOW, bid=10.27, ask=10.28, **changes):
    korea = now.astimezone(ZoneInfo("Asia/Seoul"))
    return {"code": "APAC", "pbid1": str(bid), "pask1": str(ask),
            "dymd": korea.strftime("%Y%m%d"), "dhms": korea.strftime("%H%M%S"), **changes}


def sell(reason="atr_stop_loss"):
    return TradeDecision("APAC", "sell", 98, 10.01, [reason])


def store(tmp_path, now=NOW):
    result = HoldingExitStore(tmp_path / "holding.json", "test-account")
    result.reconcile({"APAC": POSITION}, now)
    return result


def test_kis_rest_display_time_is_converted_across_midnight():
    parsed = parse_exit_quote("APAC", quote(), NOW)
    assert parsed.timestamp == NOW
    assert parsed.bid == 10.27


@pytest.mark.parametrize("changes,reason", [
    ({"dhms": ""}, "timestamp_invalid"),
    ({"pbid1": "nan"}, "price_invalid"),
    ({"pbid1": True}, "price_invalid"),
    ({"pbid1": "0"}, "price_invalid"),
    ({"pask1": "10.20"}, "crossed"),
    ({"pask1": "12"}, "spread_too_wide"),
    ({"code": "WHF"}, "symbol_mismatch"),
])
def test_untrusted_quotes_are_rejected(changes, reason):
    with pytest.raises(ExitQuoteError, match=reason):
        parse_exit_quote("APAC", quote(**changes), NOW)


@pytest.mark.parametrize("age,reason", [(61, "stale"), (86400, "stale"), (-6, "future")])
def test_actual_quote_time_is_required(age, reason):
    with pytest.raises(ExitQuoteError, match=reason):
        parse_exit_quote("APAC", quote(NOW - timedelta(seconds=age)), NOW)


def test_fetch_time_cannot_replace_missing_exchange_time():
    with pytest.raises(ExitQuoteError, match="timestamp_missing"):
        parse_exit_quote("APAC", {"code": "APAC", "pbid1": "10.27", "pask1": "10.28", "received_at": NOW.isoformat()}, NOW)


def test_same_day_normal_decline_is_observed_even_with_many_cycles(tmp_path):
    state = store(tmp_path)
    for i in range(100):
        decision, evidence = state.apply(sell(), NOW + timedelta(seconds=i), 2)
        assert decision.action == "hold"
        assert evidence["confirmations"] == 0
        assert "entry_day_observation" in decision.reasons


@pytest.mark.parametrize("reason", ["fixed_take_profit", "atr_take_profit", "trailing_profit_protection", "rsi_overbought", "max_holding_minutes"])
def test_all_normal_exits_are_observed_on_entry_day(tmp_path, reason):
    state = store(tmp_path)
    decision, _ = state.apply(sell(reason), NOW, 2)
    assert decision.action == "hold"


def test_emergency_stop_can_exit_on_entry_day_and_without_observation_state(tmp_path):
    state = HoldingExitStore(tmp_path / "absent.json", "test-account")
    decision, evidence = state.apply(sell("fixed_stop_loss"), NOW, 2)
    assert decision.action == "sell"
    assert evidence["classification"] == "emergency"


def test_two_following_trading_dates_confirm_without_minute_inflation(tmp_path):
    state = store(tmp_path)
    first = NOW + timedelta(days=1)
    for _ in range(3):
        decision, evidence = state.apply(sell(), first, 2)
        assert decision.action == "hold" and evidence["confirmations"] == 1
    # Recreate the store as a process restart; persisted entry and evidence survive.
    state = HoldingExitStore(state.path, "test-account")
    decision, evidence = state.apply(sell(), NOW + timedelta(days=2), 2)
    assert decision.action == "sell" and evidence["confirmations"] == 2


def test_recovery_resets_confirmation(tmp_path):
    state = store(tmp_path)
    state.apply(sell(), NOW + timedelta(days=1), 2)
    state.apply(TradeDecision("APAC", "hold", 0, 10.30), NOW + timedelta(days=1, minutes=1), 2)
    decision, evidence = state.apply(sell(), NOW + timedelta(days=2), 2)
    assert decision.action == "hold" and evidence["confirmations"] == 1


def test_weekend_and_thanksgiving_are_not_confirmation_days(tmp_path):
    before = datetime(2026, 11, 24, 17, tzinfo=timezone.utc)
    state = store(tmp_path, before)
    state.apply(sell(), before + timedelta(days=1), 2)  # Wednesday
    holiday, _ = state.apply(sell(), before + timedelta(days=2), 2)
    assert holiday.action == "hold"
    after, evidence = state.apply(sell(), before + timedelta(days=3), 2)  # Friday
    assert after.action == "sell" and evidence["confirmations"] == 2


def test_missed_trading_day_starts_confirmation_again(tmp_path):
    state = store(tmp_path)
    state.apply(sell(), NOW + timedelta(days=1), 2)
    decision, evidence = state.apply(sell(), NOW + timedelta(days=3), 2)
    assert decision.action == "hold" and evidence["confirmations"] == 1


def test_closed_then_reentered_same_price_gets_new_entry_day(tmp_path):
    state = store(tmp_path)
    state.apply(sell(), NOW + timedelta(days=1), 2)
    state.reconcile({}, NOW + timedelta(days=1))
    state.reconcile({"APAC": POSITION}, NOW + timedelta(days=2))
    decision, evidence = state.apply(sell(), NOW + timedelta(days=2), 2)
    assert decision.action == "hold" and evidence["entry_date"] == "2026-10-22"


def test_account_binding_and_corruption_do_not_adopt_another_account(tmp_path):
    state = store(tmp_path)
    with pytest.raises(ValueError):
        HoldingExitStore(state.path, "wrong-account").apply(sell(), NOW, 2)
    state.path.write_text("broken", encoding="utf-8")
    with pytest.raises(ValueError):
        state.apply(sell(), NOW, 2)
    assert state.apply(sell("fixed_stop_loss"), NOW, 2)[0].action == "sell"


def apac_data():
    data = json.loads((Path(__file__).parent / "fixtures/apac-exit-20261020.json").read_text(encoding="utf-8"))
    return [Bar(**bar) for bar in data["bars"]], StrategyConfig(**data["strategy"])


def test_actual_apac_bars_no_longer_trigger_subcent_atr_exit():
    bars, config = apac_data()
    original = TechnicalStrategy(config).protective_exit("APAC", bars, replace(POSITION, market_value=10.27))
    assert original.reasons == ["atr_stop_loss"]
    changed = replace(config, atr_stop_floor_pct=0.01, atr_take_profit_floor_pct=0.02)
    strategy = TechnicalStrategy(changed)
    assert strategy.protective_exit("APAC", bars, replace(POSITION, market_value=10.27)) is None
    diag = exit_diagnostics(strategy, bars, POSITION)
    assert diag.atr_stop_price == pytest.approx(10.197)
    assert diag.atr_take_profit_price == pytest.approx(10.506)
    assert diag.fixed_stop_price == pytest.approx(9.991)
    assert strategy.protective_exit("APAC", [], replace(POSITION, market_value=9.98)).reasons == ["fixed_stop_loss"]


class Market:
    def __init__(self, now=NOW, bid=10.27):
        self.now, self.bid = now, bid
        self.positions = {"APAC": POSITION}
        self.refreshes = []
        self.payload = None

    def list_positions(self, refresh=False):
        self.refreshes.append(refresh)
        return dict(self.positions)

    def get_account(self, refresh=False):
        self.refreshes.append(refresh)
        return AccountSnapshot(62, 72.30, 62)

    def get_stock_bars(self, *args, **kwargs):
        return {"APAC": apac_data()[0]}

    def get_best_quote(self, symbol):
        return self.payload if self.payload is not None else quote(self.now, self.bid, self.bid + .01)

    def submit_order(self, order):
        raise AssertionError("No network or real submission is permitted in this replay")


def engine(tmp_path, market):
    _, strategy = apac_data()
    strategy = replace(strategy, atr_stop_floor_pct=.01, atr_take_profit_floor_pct=.02)
    paths = StrategyArtifactPaths.from_root(tmp_path)
    guard = AutomaticOrderGuard(paths, TradingSessionStore(tmp_path / "session.json"), AuditLogger(paths.audit_log_path))
    result = TradingEngine(AppConfig(broker="kis", mode="dry_run", symbols=["APAC"], strategy=strategy),
                           broker=market, market_data=market, clock=lambda: market.now,
                           trading_settings=TradingSettings(), trading_session_state=TradingSessionState(),
                           strategy_artifact_paths=paths, automatic_order_guard=guard)
    result.holding_exit_policy = EXIT_POLICY
    return result


def test_engine_refreshes_cached_balance_and_marks_at_fresh_bid(tmp_path):
    market = Market()
    result = engine(tmp_path, market).run_once()[0]
    assert result["decision"].action == "hold"
    assert result["exit_evidence"]["quote"]["bid"] == 10.27
    assert result["exit_evidence"]["quote"]["timestamp"] == NOW.isoformat()
    assert market.refreshes and all(market.refreshes)
    assert result["exit_diagnostics"].price_source == "kis_best_bid"
    assert result["exit_diagnostics"].price_timestamp == NOW.isoformat()


@pytest.mark.parametrize("payload,reason", [(quote(NOW-timedelta(minutes=5)), "exit_quote_stale"),
                                          (quote(pask1="15"), "exit_quote_spread_too_wide")])
def test_engine_never_sells_on_untrusted_quote(tmp_path, payload, reason):
    market = Market(bid=9)
    market.payload = payload
    result = engine(tmp_path, market).run_once()[0]
    assert result["order"] is None
    assert result["decision"].reasons == [reason]


def test_emergency_reaches_dry_run_boundary_despite_entry_day(tmp_path):
    market = Market(bid=9.98)
    result = engine(tmp_path, market).run_once()[0]
    assert result["decision"].reasons == ["fixed_stop_loss"]
    assert result["response"]["status"] == "dry_run"
    assert result["exit_evidence"]["final_quote"]["bid"] == 9.98


def test_closed_position_is_removed_on_next_cycle(tmp_path):
    market = Market()
    trader = engine(tmp_path, market)
    trader.run_once()
    market.positions = {}
    trader.run_once()
    assert trader._exit_positions == {}
    assert json.loads(trader._holding_exit_store.path.read_text())["positions"] == {}


def test_final_price_recovery_cancels_prepared_emergency_sell(tmp_path):
    market = Market(bid=9.98)
    trader = engine(tmp_path, market)
    trader._prepare_exit_positions(market.positions)
    trader._exit_bars["APAC"] = apac_data()[0]
    market.bid = 10.30
    _, reason = trader._exit_submit_check(OrderRequest("APAC", "sell", qty=1))
    assert reason == "exit_signal_changed"


def test_final_quantity_change_cancels_exit(tmp_path):
    market = Market(bid=9.98)
    trader = engine(tmp_path, market)
    trader._prepare_exit_positions(market.positions)
    trader._exit_bars["APAC"] = apac_data()[0]
    market.positions = {}
    _, reason = trader._exit_submit_check(OrderRequest("APAC", "sell", qty=1))
    assert reason == "exit_position_changed"


def test_full_engine_adaptive_exit_survives_restart_then_stops_after_fill(tmp_path):
    market = Market(bid=10.18)  # normal 1% ATR stop, above the 3% emergency stop
    trader = engine(tmp_path, market)
    entry_day = trader.run_once()[0]
    assert entry_day["decision"].action == "hold" and entry_day["order"] is None
    market.now += timedelta(days=1)
    next_day = engine(tmp_path, market).run_once()[0]
    assert next_day["decision"].action == "hold"
    assert next_day["exit_evidence"]["observation"]["confirmations"] == 1
    market.now += timedelta(days=1)
    trader = engine(tmp_path, market)
    confirmed = trader.run_once()[0]
    assert confirmed["decision"].action == "sell"
    assert confirmed["response"]["status"] == "dry_run"
    assert confirmed["exit_evidence"]["final_order"]["limit_price"] == 10.18
    market.positions = {}
    assert all(row["decision"].action != "sell" for row in trader.run_once())


def test_observation_state_damage_still_allows_emergency_in_engine(tmp_path):
    market = Market()
    trader = engine(tmp_path, market)
    trader.run_once()
    trader._holding_exit_store.path.write_text("broken", encoding="utf-8")
    market.bid = 9.98
    emergency = trader.run_once()[0]
    assert emergency["decision"].reasons == ["fixed_stop_loss"]
    assert emergency["response"]["status"] == "dry_run"


@pytest.mark.parametrize("payload", [[], {"schema_version": 1, "account_digest": "test-account", "positions": {"APAC": []}},
                                   {"schema_version": 1, "account_digest": "test-account", "positions": {"APAC": {"identity": [1, 1]}}}])
def test_invalid_observation_structure_is_a_controlled_failure(tmp_path, payload):
    state = store(tmp_path)
    state.path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        state.apply(sell(), NOW, 2)


def test_automatic_emergency_survives_history_outage_without_new_entry_selection(tmp_path, monkeypatch):
    market = Market(bid=9.98)
    trader = engine(tmp_path, market)
    trader.trading_settings = TradingSettings(auto_symbol_selection_enabled=True)
    def unavailable(*args, **kwargs):
        raise OSError("history endpoint unavailable")
    monkeypatch.setattr(market, "get_stock_bars", unavailable)
    monkeypatch.setattr("nasdaq_auto_trader.engine_automatic_cycle.prepare_production_automatic_selection",
                        lambda *args: pytest.fail("Emergency must precede unrelated new-entry selection"))
    emergency = trader.run_once()[0]
    assert emergency["decision"].reasons == ["fixed_stop_loss"]
    assert emergency["response"]["status"] == "dry_run"


def test_no_authority_is_created_by_the_new_exit_policy(tmp_path):
    market = Market(bid=9.98)
    trader = engine(tmp_path, market)
    trader._prepare_exit_positions(market.positions)
    trader._exit_bars["APAC"] = apac_data()[0]
    trader.config = replace(trader.config, mode="live", allow_live_trading=True,
                            live_environment_authorized=True)
    result = trader._submit_or_block_order(OrderRequest("APAC", "sell", qty=1, limit_price=9.98))
    assert result["status"] == "blocked"
    assert result.get("submitted_order") is not True


def test_rule_emergency_survives_history_outage(tmp_path, monkeypatch):
    market = Market(bid=9.98)
    trader = engine(tmp_path, market)
    def unavailable(*args, **kwargs):
        raise OSError("history endpoint unavailable")
    monkeypatch.setattr(market, "get_stock_bars", unavailable)
    emergency = trader.run_once()[0]
    assert emergency["decision"].reasons == ["fixed_stop_loss"]
    assert emergency["response"]["status"] == "dry_run"
