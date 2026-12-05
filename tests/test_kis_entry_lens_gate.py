"""KIS entry paths treat the AI Agent Lens as a veto or size reducer only."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from nasdaq_auto_trader.ai_agent_lens.debate import verify_setup
from nasdaq_auto_trader.ai_agent_lens.entry_gate import EntryLensFacts, EntryLensHooks
from nasdaq_auto_trader.ai_agent_lens.guards import KillSwitchMonitor
from nasdaq_auto_trader.ai_agent_lens.packet import SCHEMA
from nasdaq_auto_trader.broker import AlpacaCredentials, KISCredentials
from nasdaq_auto_trader.config import (
    AiAgentLensSettings,
    AppConfig,
    load_config,
    validate_trading_mode,
)
from nasdaq_auto_trader.config_errors import TradingModeValidationError
from nasdaq_auto_trader.engine import TradingEngine
from nasdaq_auto_trader.live_canary_runner import LiveCanaryRunRequest, run_live_canary
from nasdaq_auto_trader.models import AccountSnapshot, Bar, OrderRequest
from nasdaq_auto_trader.risk import RiskConfig
from tests.ai_decision_fixtures import compact_strategy
from tests.live_canary_runner_fixtures import (
    SESSION,
    NOW,
    FakeKIS,
    armed_canary,
)
from tests.test_live_canary_runner import _run


NOW_ET = datetime(2026, 7, 17, 14, 0, tzinfo=UTC)


def _approved_packet(event: str = "LONG_SETUP") -> dict:
    return {
        "schema": SCHEMA,
        "event": event,
        "symbol": "NASDAQ:WBD",
        "timeframe": "D",
        "time": "2026-07-16T20:00:00Z",
        "state_code": "LENS|WBD|D|TREND_UP|L90|S10|LONG:ACTIVE",
        "candle": {"pattern": "NONE", "direction": "bull"},
        "regime": "TREND_UP",
        "trend": {"htf_bias": "UP"},
        "momentum": {"rsi": 61.0, "macd_hist": 0.2, "macd_hist_rising": True},
        "strength": {"adx": 28.0, "di_plus": 30.0, "di_minus": 12.0},
        "volatility": {"atr": 1.5, "atr_percentile": 40.0},
        "volume": {"relative": 1.4},
        "structure": {"bias": "BULLISH", "event": "NONE"},
        "scores": {
            "long": 90,
            "short": 10,
            "threshold": 70,
            "long_factors": {
                "trend": 20,
                "momentum": 20,
                "strength": 20,
                "volume": 12,
                "htf": 18,
            },
            "short_factors": {
                "trend": 0,
                "momentum": 0,
                "strength": 0,
                "volume": 0,
                "htf": 10,
            },
        },
        "trade": {
            "side": "LONG",
            "status": "ACTIVE",
            "entry": 19.0,
            "stop": 17.0,
            "target_1": 22.0,
            "target_2": 25.0,
            "bars_since_entry": 0,
        },
    }


def _debate(kind: str):
    if kind == "APPROVE":
        return verify_setup(_approved_packet())
    if kind == "REDUCE_SIZE":
        packet = _approved_packet()
        packet["trend"] = {"htf_bias": "N/A"}
        return verify_setup(packet)
    packet = _approved_packet()
    packet["regime"] = "HIGH_VOLATILITY"
    return verify_setup(packet)


def _bars(symbol: str = "WBD") -> tuple[Bar, Bar]:
    return (
        Bar(symbol, "2026-07-15T20:00:00Z", 18, 19, 17, 18.5, 1_000_000),
        Bar(symbol, "2026-07-16T20:00:00Z", 18.5, 19.2, 18, 19.0, 1_200_000),
    )


def _stale_bars(symbol: str = "WBD") -> tuple[Bar, Bar]:
    return (
        Bar(symbol, "2026-07-08T20:00:00Z", 18, 19, 17, 18.5, 1_000_000),
        Bar(symbol, "2026-07-16T20:00:00Z", 18.5, 19.2, 18, 19.0, 1_200_000),
    )


def _hooks(tmp_path: Path, bars: tuple[Bar, ...] | None = None, **facts: object) -> EntryLensHooks:
    series = _bars() if bars is None else bars

    def bars_for(symbol: str) -> tuple[tuple[Bar, ...], None]:
        return series, None

    return EntryLensHooks(
        bars_for=bars_for,
        monitor=facts.pop("monitor", None),  # type: ignore[arg-type]
        facts=EntryLensFacts(as_of=NOW_ET, **facts),  # type: ignore[arg-type]
        journal_path=tmp_path / "lens.jsonl",
    )


class RecordingKIS:
    def __init__(self) -> None:
        self.orders: list[OrderRequest] = []

    def submit_order(self, order: OrderRequest) -> dict[str, str]:
        self.orders.append(order)
        return {"status": "accepted", "id": "kis-1"}


class PoorKIS(FakeKIS):
    def get_account(self, refresh: bool = False) -> AccountSnapshot:
        return AccountSnapshot(10.0, 10.0, 10.0)

    def get_overseas_buying_power(self, symbol: str, order_price: float) -> float:
        return 10.0


def _lens_settings(tmp_path: Path, **overrides: object) -> AiAgentLensSettings:
    values: dict[str, object] = {
        "enabled": True,
        "journal_path": str(tmp_path / "lens.jsonl"),
    }
    values.update(overrides)
    return AiAgentLensSettings(**values)  # type: ignore[arg-type]


def _canary_config(tmp_path: Path, *, enabled: bool, authorized: bool = True, **overrides: object) -> tuple:
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths, config, executable = armed_canary(tmp_path)
    config = replace(
        config,
        live_environment_authorized=authorized,
        ai_agent_lens=_lens_settings(tmp_path, enabled=enabled, **overrides),
    )
    return paths, config, executable


def _run_canary(tmp_path: Path, broker: FakeKIS, *, enabled: bool, hooks: EntryLensHooks | None = None, authorized: bool = True, **overrides: object):
    paths, config, executable = _canary_config(
        tmp_path, enabled=enabled, authorized=authorized, **overrides,
    )
    result = run_live_canary(
        LiveCanaryRunRequest(
            config,
            1,
            broker,
            paths,
            executable,
            lambda: "b" * 64,
            lambda: NOW,
            lambda _: None,
            lambda _: SESSION,
            entry_lens=hooks,
        )
    )
    return result, broker, paths


def _engine(
    broker: RecordingKIS,
    tmp_path: Path,
    *,
    enabled: bool = True,
    broker_name: str = "kis",
    confirmation: bool = True,
    authorized: bool = True,
) -> TradingEngine:
    kis = KISCredentials("app", "secret", "12345678", paper=False)
    alpaca = AlpacaCredentials("alpaca-key", "alpaca-secret", paper=False)
    return TradingEngine(
        AppConfig(
            mode="live",
            broker=broker_name,  # type: ignore[arg-type]
            symbols=["QQQ"],
            allow_live_trading=True,
            live_environment_authorized=authorized,
            regular_market_hours_only=False,
            kis=kis,
            alpaca=alpaca,
            ai_agent_lens=_lens_settings(tmp_path, enabled=enabled),
        ),
        broker=broker,
        market_data=broker,
        clock=lambda: NOW_ET,
        live_order_confirmation=confirmation,
    )


def _journal(tmp_path: Path) -> list[dict]:
    path = tmp_path / "lens.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_canary_flag_off_matches_existing_buy_and_ignores_bars(tmp_path: Path) -> None:
    paths, config, executable = armed_canary(tmp_path)
    plain = FakeKIS({})
    baseline = _run(config, paths, executable, plain)
    calls: list[str] = []

    def bars_for(symbol: str):
        calls.append(symbol)
        raise AssertionError("disabled lens must not read bars")

    broker = FakeKIS({})
    result, _, _ = _run_canary(
        tmp_path,
        broker,
        enabled=False,
        hooks=EntryLensHooks(bars_for=bars_for, journal_path=tmp_path / "lens.jsonl"),
    )

    assert baseline.posts == 1
    assert result.posts == 1
    assert broker.posts == plain.posts
    assert broker.submitted_orders[0].qty == plain.submitted_orders[0].qty == 1
    assert broker.submitted_orders[0].side == "buy"
    assert calls == []
    assert _journal(tmp_path) == []


@pytest.mark.parametrize(
    ("kind", "posts", "reason"),
    [
        ("VETO", 0, "lens_veto"),
        ("REDUCE_SIZE", 0, "lens_reduce_size_below_one_share"),
        ("APPROVE", 1, "lens_approve"),
    ],
)
def test_canary_verdict_cannot_create_or_enlarge_the_one_share_buy(tmp_path: Path, kind: str, posts: int, reason: str) -> None:
    broker = FakeKIS({})
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate(kind),
    ):
        result, broker, _ = _run_canary(tmp_path, broker, enabled=True, hooks=_hooks(tmp_path))

    assert result.posts == posts
    assert broker.posts == posts
    if posts:
        assert broker.submitted_orders[0].qty == 1
        assert broker.submitted_orders[0].side == "buy"
    else:
        assert broker.submitted_orders == []
    journal = _journal(tmp_path)
    assert journal[-1]["verdict"] == kind if kind != "REDUCE_SIZE" else journal[-1]["verdict"] == "REDUCE_SIZE"
    assert journal[-1]["reason"] == reason
    assert journal[-1]["submitted_order"] is False
    assert journal[-1]["stage"] == 1
    assert set(journal[-1]["scores"]["long_factors"]) == {
        "trend",
        "momentum",
        "strength",
        "volume",
        "htf",
    }


def test_canary_real_debate_on_a_closed_bar_vetoes_without_an_order(tmp_path: Path) -> None:
    broker = FakeKIS({})
    result, broker, _ = _run_canary(tmp_path, broker, enabled=True, hooks=_hooks(tmp_path))

    assert result.posts == 0
    assert broker.submitted_orders == []
    assert _journal(tmp_path)[-1]["verdict"] == "VETO"
    assert _journal(tmp_path)[-1]["submitted_order"] is False


def test_canary_approve_still_obeys_cash_gate_and_entry_window(tmp_path: Path) -> None:
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("APPROVE"),
    ):
        poor, poor_broker, _ = _run_canary(
            tmp_path / "poor",
            PoorKIS({}),
            enabled=True,
            hooks=_hooks(tmp_path / "poor"),
        )
        paths, config, executable = _canary_config(tmp_path / "early", enabled=True)
        early_broker = FakeKIS({})
        early = run_live_canary(
            LiveCanaryRunRequest(
                config,
                1,
                early_broker,
                paths,
                executable,
                lambda: "b" * 64,
                lambda: NOW,
                lambda _: None,
                lambda _: replace_session_closed(),
                entry_lens=_hooks(tmp_path / "early"),
            )
        )

    assert poor.posts == 0 and poor_broker.submitted_orders == []
    assert early.posts == 0 and early_broker.submitted_orders == []


def test_canary_kill_switch_halts_entry(tmp_path: Path) -> None:
    cases = {
        "daily_loss_limit": _hooks(
            tmp_path / "loss",
            monitor=_seed_losses_monitor(),
            equity_day="2026-07-17",
            equity=97.0,
        ),
        "consecutive_losses": _hooks(
            tmp_path / "streak",
            monitor=_seed_streak_monitor(),
        ),
        "slippage": _hooks(tmp_path / "slip", slippage_pct=0.6),
        "stale_market_data": _hooks(tmp_path / "stale", bars=_stale_bars()),
    }
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("APPROVE"),
    ):
        for code, hooks in cases.items():
            broker = FakeKIS({})
            root = hooks.journal_path.parent  # type: ignore[union-attr]
            result, broker, _ = _run_canary(root, broker, enabled=True, hooks=hooks)
            assert broker.submitted_orders == [], code
            assert result.posts == 0
            assert _journal(root)[-1]["kill_switch"] == code
            assert _journal(root)[-1]["submitted_order"] is False


def test_canary_rejects_a_loosened_kill_switch_and_live_env_off(tmp_path: Path) -> None:
    broker = FakeKIS({})
    result, broker, _ = _run_canary(
        tmp_path / "loose",
        broker,
        enabled=True,
        daily_loss_limit_pct=3.0,
    )
    assert result.posts == 0
    assert broker.submitted_orders == []

    unauthorized = FakeKIS({})
    blocked, unauthorized, _ = _run_canary(
        tmp_path / "env",
        unauthorized,
        enabled=True,
        hooks=_hooks(tmp_path / "env"),
        authorized=False,
    )
    assert blocked.status.value == "blocked"
    assert unauthorized.submitted_orders == []
    assert "environment authorization" in blocked.reason


def test_engine_flag_off_submits_the_original_quantity(tmp_path: Path) -> None:
    order = OrderRequest("QQQ", "buy", qty=4, limit_price=10)
    off = RecordingKIS()
    default = RecordingKIS()
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        side_effect=AssertionError("disabled lens must not debate"),
    ):
        disabled = _engine(off, tmp_path / "off", enabled=False)
        untouched = TradingEngine(
            replace(disabled.config, ai_agent_lens=AiAgentLensSettings()),
            broker=default,
            market_data=default,
            clock=lambda: NOW_ET,
            live_order_confirmation=True,
        )
        disabled_response = disabled._submit_or_block_order(order, entry_bars=_bars("QQQ"))
        default_response = untouched._submit_or_block_order(order, entry_bars=_bars("QQQ"))

    assert off.orders[0].qty == default.orders[0].qty == 4
    assert disabled_response["status"] == default_response["status"]
    assert _journal(tmp_path / "off") == []


@pytest.mark.parametrize(
    ("kind", "qty", "reason"),
    [
        ("VETO", None, "lens_veto"),
        ("REDUCE_SIZE", 2, "lens_reduce_size"),
        ("APPROVE", 4, "lens_approve"),
    ],
)
def test_engine_verdict_only_shrinks_a_kis_buy(tmp_path: Path, kind: str, qty: int | None, reason: str) -> None:
    broker = RecordingKIS()
    engine = _engine(broker, tmp_path)
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate(kind),
    ):
        response = engine._submit_or_block_order(
            OrderRequest("QQQ", "buy", qty=4, limit_price=10),
            entry_bars=_bars("QQQ"),
            entry_lens_facts=EntryLensFacts(as_of=NOW_ET),
        )

    if qty is None:
        assert broker.orders == []
        assert response["status"] == "blocked"
        assert response["reason"] == reason
        assert response["submitted_order"] is False
    else:
        assert broker.orders[0].qty == qty
        assert broker.orders[0].qty <= 4
        assert broker.orders[0].side == "buy"
    record = _journal(tmp_path)[-1]
    assert record["submitted_order"] is False
    assert record["verdict"] == ("VETO" if kind == "VETO" else kind)
    assert record["reason"] == reason


def test_engine_approve_cannot_enlarge_and_keeps_live_confirmation(tmp_path: Path) -> None:
    approved = replace(_debate("APPROVE"), size_multiplier=9)
    broker = RecordingKIS()
    engine = _engine(broker, tmp_path)
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=approved,
    ):
        response = engine._submit_or_block_order(
            OrderRequest("QQQ", "buy", qty=4, limit_price=10),
            entry_bars=_bars("QQQ"),
            entry_lens_facts=EntryLensFacts(as_of=NOW_ET),
        )
    assert response.get("status") != "blocked"
    assert broker.orders[0].qty == 4

    quiet = RecordingKIS()
    unconfirmed = _engine(quiet, tmp_path / "confirm", confirmation=False)
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("APPROVE"),
    ):
        blocked = unconfirmed._submit_or_block_order(
            OrderRequest("QQQ", "buy", qty=4, limit_price=10),
            entry_bars=_bars("QQQ"),
            entry_lens_facts=EntryLensFacts(as_of=NOW_ET),
        )
    assert blocked["reason"] == "live_order_confirmation_required"
    assert quiet.orders == []


def test_engine_reduce_size_lowers_notional_without_raising_it(tmp_path: Path) -> None:
    broker = RecordingKIS()
    engine = _engine(broker, tmp_path)
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("REDUCE_SIZE"),
    ):
        engine._submit_or_block_order(
            OrderRequest("QQQ", "buy", notional=100.0, limit_price=10),
            entry_bars=_bars("QQQ"),
            entry_lens_facts=EntryLensFacts(as_of=NOW_ET),
        )
    assert broker.orders[0].notional == 50.0
    assert broker.orders[0].notional < 100


def test_engine_kill_switch_halts_entry_but_not_an_exit(tmp_path: Path) -> None:
    codes = {
        "daily_loss_limit": (
            _seed_losses_monitor(),
            EntryLensFacts(as_of=NOW_ET, equity_day="2026-07-17", equity=97),
            _bars("QQQ"),
        ),
        "consecutive_losses": (
            _seed_streak_monitor(),
            EntryLensFacts(as_of=NOW_ET),
            _bars("QQQ"),
        ),
        "slippage": (
            None,
            EntryLensFacts(as_of=NOW_ET, slippage_pct=0.6),
            _bars("QQQ"),
        ),
        "stale_market_data": (
            None,
            EntryLensFacts(as_of=NOW_ET),
            _stale_bars("QQQ"),
        ),
    }
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("APPROVE"),
    ):
        for code, (monitor, facts, bars) in codes.items():
            broker = RecordingKIS()
            root = tmp_path / code
            engine = _engine(broker, root)
            if monitor is not None:
                engine.entry_lens_monitor = monitor
            response = engine._submit_or_block_order(
                OrderRequest("QQQ", "buy", qty=4, limit_price=10),
                entry_bars=bars,
                entry_lens_facts=facts,
            )
            assert broker.orders == [], code
            assert response["reason"] == f"lens_kill_switch:{code}"
            assert _journal(root)[-1]["submitted_order"] is False

    sell_broker = RecordingKIS()
    sell_engine = _engine(sell_broker, tmp_path / "sell")
    sell_engine.entry_lens_monitor = _seed_streak_monitor()
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        side_effect=AssertionError("an exit is not a lens entry"),
    ):
        sell_engine._submit_or_block_order(
            OrderRequest("QQQ", "sell", qty=1, limit_price=10),
            entry_bars=_bars("QQQ"),
        )
    assert sell_broker.orders[0].side == "sell"
    assert sell_broker.orders[0].qty == 1


def test_engine_lens_does_not_gate_alpaca_and_blocks_without_allow_live(tmp_path: Path) -> None:
    broker = RecordingKIS()
    engine = _engine(broker, tmp_path, broker_name="alpaca")
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("VETO"),
    ):
        engine._submit_or_block_order(
            OrderRequest("QQQ", "buy", qty=4, limit_price=10),
            entry_bars=_bars("QQQ"),
        )
    assert broker.orders[0].qty == 4

    live = RecordingKIS()
    gated = _engine(live, tmp_path / "live")
    gated.config = replace(gated.config, live_environment_authorized=False)
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("APPROVE"),
    ):
        response = gated._submit_or_block_order(
            OrderRequest("QQQ", "buy", qty=4, limit_price=10),
            entry_bars=_bars("QQQ"),
            entry_lens_facts=EntryLensFacts(as_of=NOW_ET),
        )
    assert response["reason"] == "live_environment_unauthorized"
    assert response["submitted_order"] is False
    assert live.orders == []


def test_cycle_passes_closed_bars_into_the_kis_buy(tmp_path: Path) -> None:
    class Bars:
        def get_stock_bars(self, symbols, timeframe, start, end=None, limit=1000):
            return {symbol: _cycle_bars(symbol) for symbol in symbols}

    clock = datetime(2026, 6, 19, 21, 0, tzinfo=UTC)
    common = dict(
        mode="live",
        broker="kis",
        symbols=["QQQ"],
        allow_live_trading=True,
        live_environment_authorized=True,
        regular_market_hours_only=False,
        kis=KISCredentials("app", "secret", "12345678", paper=False),
        strategy=compact_strategy(),
        risk=RiskConfig(order_qty=4, max_position_pct=0.5, min_cash_buffer_pct=0, risk_per_trade_pct=0),
    )
    account = AccountSnapshot(100_000, 100_000, 100_000)

    def build(enabled: bool, broker: RecordingKIS) -> TradingEngine:
        return TradingEngine(
            AppConfig(
                ai_agent_lens=_lens_settings(tmp_path / ("on" if enabled else "off"), enabled=enabled),
                **common,  # type: ignore[arg-type]
            ),
            broker=broker,
            market_data=Bars(),
            account=account,
            positions={},
            clock=lambda: clock,
            live_order_confirmation=True,
        )

    off = RecordingKIS()
    on = RecordingKIS()
    with patch(
        "nasdaq_auto_trader.ai_agent_lens.entry_gate.verify_setup",
        return_value=_debate("REDUCE_SIZE"),
    ):
        build(False, off).run_once()
        build(True, on).run_once()

    assert off.orders and off.orders[0].qty == 4
    assert on.orders and on.orders[0].qty == 2
    assert on.orders[0].qty < off.orders[0].qty


def test_config_keys_default_off_until_boolean_enabled(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    missing.write_text("{}", encoding="utf-8")
    config = load_config(missing, environ={})
    assert config.ai_agent_lens == AiAgentLensSettings()
    assert config.ai_agent_lens.enabled is False

    text = tmp_path / "text.json"
    text.write_text(json.dumps({"ai_agent_lens": {"enabled": "true"}}), encoding="utf-8")
    assert load_config(text, environ={}).ai_agent_lens.enabled is False

    live = tmp_path / "config.kis.json"
    live.write_text(
        json.dumps(
            {
                "mode": "live",
                "broker": "kis",
                "allow_live_trading": True,
                "ai_agent_lens": {
                    "enabled": True,
                    "journal_path": "logs/ai_agent_lens_journal.jsonl",
                    "score_threshold": 70,
                    "chart_timeframe": "",
                    "htf_timeframe": "240",
                    "block_high_volatility": True,
                    "daily_loss_limit_pct": 2.0,
                    "max_slippage_pct": 0.5,
                },
            }
        ),
        encoding="utf-8",
    )
    blocked = load_config(live, environ={})
    assert blocked.ai_agent_lens.enabled is True
    assert blocked.live_environment_authorized is False
    with pytest.raises(TradingModeValidationError):
        validate_trading_mode(blocked)
    allowed = load_config(
        live,
        environ={
            "NASDAQ_AUTO_TRADER_ALLOW_LIVE": "YES",
            "KIS_APP_KEY": "app",
            "KIS_APP_SECRET": "secret",
            "KIS_ACCOUNT_NO": "12345678",
        },
    )
    assert allowed.live_environment_authorized is True
    assert allowed.ai_agent_lens.journal_path == "logs/ai_agent_lens_journal.jsonl"
    assert allowed.ai_agent_lens.score_threshold == 70
    assert allowed.ai_agent_lens.daily_loss_limit_pct == 2.0
    assert allowed.ai_agent_lens.max_slippage_pct == 0.5


def _seed_losses_monitor() -> KillSwitchMonitor:
    monitor = KillSwitchMonitor()
    monitor.observe_equity("2026-07-17", 100.0, "2026-07-17T13:00:00+00:00")
    return monitor


def _seed_streak_monitor() -> KillSwitchMonitor:
    monitor = KillSwitchMonitor()
    monitor.observe_closed_trade(-1, "t1")
    monitor.observe_closed_trade(-1, "t2")
    monitor.observe_closed_trade(-1, "t3")
    assert monitor.halted
    return monitor


def _cycle_bars(symbol: str) -> list[Bar]:
    start = datetime(2026, 4, 1, tzinfo=UTC)
    bars = []
    for index in range(80):
        close = 100 + index
        stamp = (start + timedelta(days=index)).strftime("%Y-%m-%dT20:00:00Z")
        bars.append(Bar(symbol, stamp, close - 0.5, close + 1, close - 1, close, 1_000_000 + index))
    return bars


def replace_session_closed():
    from nasdaq_auto_trader.market_hours import MarketSession

    return MarketSession(
        False,
        "before_regular_open",
        "2026-07-17T09:00:00-04:00",
        "2026-07-17T09:30:00-04:00",
        "2026-07-17T16:00:00-04:00",
    )
