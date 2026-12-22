"""Stage-1 AI Agent Lens paper pipeline tests. No broker and no live orders."""

from __future__ import annotations

import ast
import random
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nasdaq_auto_trader.ai_agent_lens.clock import eastern_session_date, parse_bar_time
from nasdaq_auto_trader.ai_agent_lens.debate import ReviewerOpinion, verify_setup
from nasdaq_auto_trader.ai_agent_lens.guards import (
    HARD_CONSECUTIVE_LOSSES,
    HARD_DAILY_LOSS_LIMIT_PCT,
    HARD_DAILY_STALE_SECONDS,
    HARD_MAX_SLIPPAGE_PCT,
    HARD_STALE_GAP_MULTIPLE,
    KillSwitchConfigError,
    KillSwitchMonitor,
    stale_limit_seconds,
)
from nasdaq_auto_trader.ai_agent_lens.journal import JournalPathError, TradeJournal
from nasdaq_auto_trader.ai_agent_lens.packet import (
    SCHEMA,
    AiAgentLens,
    LensConfig,
    aggregate_higher_timeframe,
    build_risk_map,
    candle_pattern,
    classify_regime,
    score_components,
)
from nasdaq_auto_trader.ai_agent_lens.paper import (
    CURRENT_PROMOTION_STAGE,
    PROMOTION_LADDER,
    PaperConfig,
    PaperRunner,
    Stage1BoundaryError,
    deterministic_sample_bars,
)
from nasdaq_auto_trader.ai_agent_lens.ta import (
    atr,
    dmi,
    ema,
    macd_histogram,
    percentrank,
    rsi,
)
from nasdaq_auto_trader.indicators import ema as seeded_ema
from nasdaq_auto_trader.market_hours import EASTERN, NASDAQ
from nasdaq_auto_trader.models import Bar


def _hourly(closes: list[float], *, volume: float = 1_000.0, symbol: str = "QQQ") -> list[Bar]:
    start = datetime(2024, 1, 2, 14, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for index, close in enumerate(closes):
        open_ = close - 0.05
        high = max(open_, close) + 0.2
        low = min(open_, close) - 0.2
        stamp = (start + timedelta(hours=index)).strftime("%Y-%m-%dT%H:%M:%SZ")
        bars.append(Bar(symbol, stamp, open_, high, low, close, volume + index))
    return bars


def _bar(stamp: str, open_: float, high: float, low: float, close: float) -> Bar:
    return Bar("QQQ", stamp, open_, high, low, close, 1_000.0)


def _et(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=EASTERN)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _flat_bar(moment: datetime) -> Bar:
    return _bar(_stamp(moment), 99.9, 100.4, 99.5, 100.0)


def _hourly_session_bars(
    start: str,
    end: str,
    *,
    price: float = 100.0,
) -> tuple[list[Bar], list[tuple[date, int, int]]]:
    """Hourly 09:30–16:00 ET closes, including the session close print."""

    schedule = NASDAQ.schedule(start_date=start, end_date=end)
    bars: list[Bar] = []
    sessions: list[tuple[date, int, int]] = []
    for ts, row in schedule.iterrows():
        opens_at = row["market_open"].to_pydatetime().astimezone(EASTERN)
        closes_at = row["market_close"].to_pydatetime().astimezone(EASTERN)
        cursor = opens_at + timedelta(hours=1)
        moments: list[datetime] = []
        while cursor < closes_at:
            moments.append(cursor)
            cursor += timedelta(hours=1)
        if not moments or moments[-1] != closes_at:
            moments.append(closes_at)
        start_index = len(bars)
        for moment in moments:
            bars.append(
                _bar(
                    _stamp(moment),
                    price - 0.1,
                    price + 0.4,
                    price - 0.5,
                    price,
                )
            )
        sessions.append((ts.date(), start_index, len(bars)))
    return bars, sessions


def _approved_packet(event: str = "LONG_SETUP", **overrides: object) -> dict:
    packet: dict = {
        "schema": SCHEMA,
        "event": event,
        "symbol": "NASDAQ:QQQ",
        "timeframe": "D",
        "time": "2024-01-02T00:00:00Z",
        "state_code": "LENS|QQQ|D|TREND_UP|L90|S10|LONG:ACTIVE",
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
            "entry": 100.0,
            "stop": 98.0,
            "target_1": 103.0,
            "target_2": 106.0,
            "bars_since_entry": 0,
        },
    }
    packet.update(overrides)
    return packet


class IndicatorAccuracyTests(unittest.TestCase):
    def test_ema_matches_pine_recursion_not_the_repo_sma_seed(self):
        values = [1.0, 2.0, 3.0, 4.0]
        self.assertEqual(ema(values, 3)[-1], 3.125)
        self.assertEqual(seeded_ema(values, 3), 3.0)

    def test_rsi_wilder_matches_hand_calculation(self):
        values = rsi([10, 11, 12, 11, 13], 3)
        self.assertAlmostEqual(values[3], 100.0 - (100.0 / 3.0))
        self.assertAlmostEqual(values[4], 100.0 - (100.0 / 6.0))

    def test_atr_matches_wilder_hand_calculation(self):
        highs = [10, 11, 12, 13, 14]
        lows = [9, 10, 11, 12, 13]
        closes = [9.5, 10.5, 11.5, 12.5, 13.5]
        self.assertAlmostEqual(atr(highs, lows, closes, 3)[-1], 77 / 54)

    def test_macd_histogram_is_line_minus_signal(self):
        closes = [float(value) for value in range(1, 6)]
        self.assertEqual(macd_histogram(closes, fast=2, slow=3, signal=2)[0], 0.0)
        rising = [float(value) for value in range(1, 40)]
        self.assertGreater(macd_histogram(rising)[-1], 0.0)

    def test_percentrank_counts_previous_values_at_or_below_current(self):
        ranked = percentrank([1, 2, 3, 4, 5], 3)
        self.assertIsNone(ranked[2])
        self.assertEqual(ranked[3], 100.0)
        self.assertEqual(percentrank([5, 4, 3, 2, 1], 3)[3], 0.0)
        self.assertAlmostEqual(percentrank([1, 3, 2, 2], 3)[3], 200.0 / 3.0)

    def test_dmi_uptrend_has_positive_di_lead_and_bounded_adx(self):
        closes = [100.0 + index for index in range(40)]
        highs = [close + 0.6 for close in closes]
        lows = [close - 0.4 for close in closes]
        di_plus, di_minus, adx_values = dmi(highs, lows, closes, 14)
        self.assertIsNone(adx_values[10])
        self.assertIsNotNone(adx_values[30])
        self.assertGreater(di_plus[30], di_minus[30])
        self.assertGreaterEqual(adx_values[30], 0.0)
        self.assertLessEqual(adx_values[30], 100.0)

    def test_published_sample_risk_map(self):
        stop, target_1, target_2, risk = build_risk_map(70.71, 0.552, 1)
        self.assertAlmostEqual(stop, 69.882)
        self.assertAlmostEqual(target_1, 71.952)
        self.assertAlmostEqual(target_2, 73.194)
        self.assertAlmostEqual((target_2 - 70.71) / risk, 3.0)

    def test_patterns_follow_the_published_order(self):
        self.assertEqual(candle_pattern(1, 1, 1, 1, None, None, None, None, 1), "FLAT")
        self.assertEqual(
            candle_pattern(7.8, 10.4, 7.6, 10.2, 10, 8, 10.5, 7.5, 1),
            "BULLISH_ENGULFING",
        )
        self.assertEqual(
            candle_pattern(10, 10.7, 8, 10.6, 9, 9.2, 10, 8.5, 1),
            "HAMMER",
        )

    def test_high_volatility_regime_wins_over_trend(self):
        self.assertEqual(
            classify_regime(
                close=120,
                ema_slow=100,
                previous_ema_slow=90,
                adx_value=30,
                atr_percentile=90,
            ),
            "HIGH_VOLATILITY",
        )


class ScoreBoundTests(unittest.TestCase):
    def test_five_factors_stay_inside_0_to_20_and_sum_to_the_score(self):
        rng = random.Random(5)
        for _ in range(100):
            components = score_components(
                close=rng.uniform(50, 150),
                open_=rng.uniform(50, 150),
                ema_fast=rng.uniform(50, 150),
                ema_mid=rng.uniform(50, 150),
                ema_slow=rng.uniform(50, 150),
                rsi_value=rng.choice([None, rng.uniform(0, 100)]),
                macd_hist=rng.choice([None, rng.uniform(-2, 2)]),
                previous_macd_hist=rng.choice([None, rng.uniform(-2, 2)]),
                di_plus=rng.choice([None, rng.uniform(0, 60)]),
                di_minus=rng.choice([None, rng.uniform(0, 60)]),
                adx_value=rng.choice([None, rng.uniform(0, 60)]),
                relative_volume=rng.choice([None, rng.uniform(0, 3)]),
                htf_bias=rng.choice(["UP", "DOWN", "FLAT", "N/A"]),
            )
            long_parts = [
                components["long_trend"],
                components["long_momentum"],
                components["long_strength"],
                components["long_volume"],
                components["long_htf"],
            ]
            short_parts = [
                components["short_trend"],
                components["short_momentum"],
                components["short_strength"],
                components["short_volume"],
                components["short_htf"],
            ]
            self.assertEqual(components["long"], sum(long_parts))
            self.assertEqual(components["short"], sum(short_parts))
            self.assertTrue(0 <= components["long"] <= 100)
            self.assertTrue(0 <= components["short"] <= 100)
            self.assertTrue(all(0 <= part <= 20 for part in long_parts + short_parts))

    def test_missing_relative_volume_still_scores_the_pine_directional_six(self):
        bullish = score_components(
            close=11,
            open_=10,
            ema_fast=1,
            ema_mid=1,
            ema_slow=1,
            rsi_value=40,
            macd_hist=-1,
            previous_macd_hist=-1,
            di_plus=1,
            di_minus=1,
            adx_value=1,
            relative_volume=None,
            htf_bias="DOWN",
        )
        self.assertEqual(bullish["long_volume"], 6)
        self.assertEqual(bullish["short_volume"], 0)

    def test_engine_packets_keep_scores_inside_the_published_bounds(self):
        packets = AiAgentLens(LensConfig(chart_timeframe="60")).packets(
            deterministic_sample_bars(180)
        )
        self.assertGreaterEqual(len(packets), 5)
        for index, packet in enumerate(packets):
            self.assertEqual(packet["schema"], SCHEMA)
            long_score = packet["scores"]["long"]
            short_score = packet["scores"]["short"]
            self.assertTrue(0 <= long_score <= 100)
            self.assertTrue(0 <= short_score <= 100)
            self.assertEqual(long_score, sum(packet["scores"]["long_factors"].values()))
            self.assertEqual(short_score, sum(packet["scores"]["short_factors"].values()))
            self.assertEqual(len(packet["recent_candles"]), min(5, index + 1))
            self.assertEqual(packet["recent_candles"][-1]["bars_ago"], 0)
            self.assertEqual(packet["recent_candles"][-1]["c"], packet["candle"]["close"])


class NoLookaheadTests(unittest.TestCase):
    def test_prefix_packets_match_the_full_series(self):
        bars = deterministic_sample_bars(160)
        lens = AiAgentLens(LensConfig(chart_timeframe="60", htf_timeframe="240"))
        higher = aggregate_higher_timeframe(bars, "60", "240")
        full = lens.packets(bars, higher)
        for index in (20, 50, 90, 140):
            prefix_higher = [
                bar
                for bar in higher
                if parse_bar_time(bar.timestamp) < parse_bar_time(bars[index].timestamp)
            ]
            prefix = lens.packets(bars[: index + 1], prefix_higher)
            self.assertEqual(prefix[-1], full[index])

    def test_future_higher_timeframe_bar_does_not_change_past_packets(self):
        bars = _hourly([100 + index * 0.1 for index in range(30)])
        config = LensConfig(chart_timeframe="60", htf_timeframe="240")
        base = aggregate_higher_timeframe(bars, "60", "240")
        future = Bar(
            "QQQ",
            "2024-02-01T00:00:00Z",
            1,
            500,
            1,
            500,
            10,
        )
        changed = [*base, future]
        lens = AiAgentLens(config)
        self.assertEqual(lens.packets(bars, base), lens.packets(bars, changed))

    def test_swing_high_is_confirmed_only_after_the_right_side_closes(self):
        closes = [10.0] * 20
        bars = _hourly(closes)
        bars[10] = Bar(bars[10].symbol, bars[10].timestamp, 10, 20, 9, 10, 1_000)
        lens = AiAgentLens(LensConfig(chart_timeframe="60", swing_length=5))
        full = lens.packets(bars)
        self.assertIsNone(full[14]["structure"]["last_swing_high"])
        self.assertEqual(full[15]["structure"]["last_swing_high"], 20)
        self.assertIsNone(lens.packets(bars[:15])[-1]["structure"]["last_swing_high"])
        mutated = list(bars)
        mutated[19] = Bar(mutated[19].symbol, mutated[19].timestamp, 10, 50, 9, 10, 1_000)
        self.assertEqual(
            lens.packets(mutated)[15]["structure"]["last_swing_high"],
            20,
        )


class BullBearVerificationTests(unittest.TestCase):
    def test_clean_long_setup_is_approved(self):
        result = verify_setup(_approved_packet())
        self.assertEqual(result.verdict, "APPROVE")
        self.assertEqual(result.size_multiplier, 1.0)
        self.assertGreater(result.bull.confidence, result.bear.confidence)
        self.assertTrue(result.bull.evidence)
        self.assertTrue(result.bear.evidence)

    def test_unconfirmed_higher_timeframe_reduces_size_instead_of_approving(self):
        packet = _approved_packet()
        packet["trend"] = {"htf_bias": "N/A"}
        result = verify_setup(packet)
        self.assertEqual(result.verdict, "REDUCE_SIZE")
        self.assertEqual(result.size_multiplier, 0.5)
        self.assertIn("htf_not_confirmed_up", result.reasons)
        self.assertIn("htf_unconfirmed", result.bear.risk_flags)

    def test_high_volatility_and_bar_close_are_vetoed(self):
        volatile = _approved_packet()
        volatile["regime"] = "HIGH_VOLATILITY"
        volatile_result = verify_setup(volatile)
        self.assertEqual(volatile_result.verdict, "VETO")
        self.assertIn("regime_high_volatility", volatile_result.reasons)
        self.assertEqual(volatile_result.size_multiplier, 0.0)
        idle = verify_setup(_approved_packet(event="BAR_CLOSE"))
        self.assertEqual(idle.reasons[0], "no_fresh_setup")
        self.assertEqual(idle.verdict, "VETO")

    def test_reviewer_cannot_loosen_a_veto_and_can_tighten_an_approval(self):
        class Loosener:
            def review(self, packet, deterministic):
                return ReviewerOpinion("APPROVE", "ignore the bear case")

        class Tightener:
            def review(self, packet, deterministic):
                return ReviewerOpinion("VETO", "cut the long")

        loosened = verify_setup(_approved_packet(event="BAR_CLOSE"), Loosener())
        self.assertEqual(loosened.verdict, "VETO")
        self.assertEqual(loosened.reviewer_effect, "reviewer_loosening_ignored")
        tightened = verify_setup(_approved_packet(), Tightener())
        self.assertEqual(tightened.verdict, "VETO")
        self.assertEqual(tightened.reviewer_effect, "reviewer_tightened")
        self.assertEqual(tightened.size_multiplier, 0.0)

    def test_bear_case_counters_a_long_setup(self):
        packet = _approved_packet()
        packet["structure"] = {"bias": "BEARISH", "event": "BREAK_DOWN"}
        packet["trend"] = {"htf_bias": "DOWN"}
        result = verify_setup(packet)
        self.assertEqual(result.verdict, "VETO")
        self.assertIn("structure_bearish", result.reasons)
        self.assertIn("htf_bias_down", result.bear.risk_flags)


class KillSwitchTests(unittest.TestCase):
    def test_hard_thresholds_match_the_desk_limits(self):
        self.assertEqual(HARD_DAILY_LOSS_LIMIT_PCT, 2.0)
        self.assertEqual(HARD_CONSECUTIVE_LOSSES, 3)
        self.assertEqual(HARD_MAX_SLIPPAGE_PCT, 0.5)
        self.assertEqual(HARD_STALE_GAP_MULTIPLE, 1.5)
        self.assertEqual(HARD_DAILY_STALE_SECONDS, 5 * 86_400)
        with self.assertRaises(KillSwitchConfigError):
            KillSwitchMonitor(daily_loss_limit_pct=2.1)
        with self.assertRaises(KillSwitchConfigError):
            KillSwitchMonitor(max_slippage_pct=0.6)

    def test_daily_loss_limit_halts_at_two_percent(self):
        monitor = KillSwitchMonitor()
        self.assertIsNone(monitor.observe_equity("2024-01-02", 10_000, "t0"))
        self.assertIsNone(monitor.observe_equity("2024-01-02", 9_801, "t1"))
        self.assertFalse(monitor.halted)
        event = monitor.observe_equity("2024-01-02", 9_800, "t2")
        self.assertIsNotNone(event)
        self.assertEqual(event.code, "daily_loss_limit")
        self.assertTrue(monitor.halted)

    def test_three_consecutive_losses_halt_and_a_win_resets(self):
        monitor = KillSwitchMonitor()
        self.assertIsNone(monitor.observe_closed_trade(-1, "t1"))
        self.assertIsNone(monitor.observe_closed_trade(-1, "t2"))
        self.assertFalse(monitor.halted)
        event = monitor.observe_closed_trade(-1, "t3")
        self.assertEqual(event.code, "consecutive_losses")
        fresh = KillSwitchMonitor()
        fresh.observe_closed_trade(-1, "a")
        fresh.observe_closed_trade(-1, "b")
        fresh.observe_closed_trade(1, "c")
        self.assertIsNone(fresh.observe_closed_trade(-1, "d"))
        self.assertFalse(fresh.halted)

    def test_stale_gap_and_as_of_clock(self):
        monitor = KillSwitchMonitor()
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        self.assertIsNone(
            monitor.observe_bar_gap(start, start + timedelta(seconds=5_400), "60", "t")
        )
        stale = monitor.observe_bar_gap(
            start, start + timedelta(seconds=5_401), "60", "t2"
        )
        self.assertEqual(stale.code, "stale_market_data")
        self.assertEqual(stale_limit_seconds("D"), 5 * 86_400)
        daily = KillSwitchMonitor()
        self.assertIsNone(
            daily.observe_bar_gap(start, start + timedelta(days=5), "D", "daily")
        )
        tripped = daily.observe_bar_gap(
            start, start + timedelta(days=5, seconds=1), "D", "daily-late"
        )
        self.assertEqual(tripped.code, "stale_market_data")
        clock = KillSwitchMonitor()
        event = clock.observe_as_of(
            start,
            start + timedelta(hours=3),
            "60",
            "as-of",
        )
        self.assertEqual(event.code, "stale_market_data")

    def test_session_breaks_are_not_stale_and_intrasession_holes_are(self):
        passes = (
            ("friday close to monday open", _et(2024, 1, 5, 16, 0), _et(2024, 1, 8, 9, 30)),
            ("friday close to monday first hour", _et(2024, 1, 5, 16, 0), _et(2024, 1, 8, 10, 30)),
            ("mlk holiday friday to tuesday", _et(2024, 1, 12, 16, 0), _et(2024, 1, 16, 10, 30)),
            ("july 4 early close to next open", _et(2024, 7, 3, 13, 0), _et(2024, 7, 5, 10, 30)),
            ("dst spring weekend", _et(2024, 3, 8, 16, 0), _et(2024, 3, 11, 10, 30)),
            ("dst fall weekend", _et(2024, 11, 1, 16, 0), _et(2024, 11, 4, 10, 30)),
            ("exact 1.5h inside the session", _et(2024, 1, 2, 10, 30), _et(2024, 1, 2, 12, 0)),
        )
        monitor = KillSwitchMonitor()
        for label, previous, current in passes:
            with self.subTest(label=label):
                self.assertIsNone(monitor.observe_bar_gap(previous, current, "60", label))
        self.assertFalse(monitor.halted)

        halts = (
            ("two missing hourly bars", _et(2024, 1, 2, 10, 30), _et(2024, 1, 2, 13, 30)),
            ("one second over the in-session limit", _et(2024, 1, 2, 10, 30), _et(2024, 1, 2, 12, 0, 1)),
            ("missing wednesday", _et(2024, 1, 2, 16, 0), _et(2024, 1, 4, 10, 30)),
            ("missing monday", _et(2024, 1, 5, 16, 0), _et(2024, 1, 9, 10, 30)),
            ("hole before an early close", _et(2024, 7, 3, 10, 30), _et(2024, 7, 3, 13, 0)),
        )
        for label, previous, current in halts:
            with self.subTest(label=label):
                fresh = KillSwitchMonitor()
                event = fresh.observe_bar_gap(previous, current, "60", label)
                self.assertIsNotNone(event)
                self.assertEqual(event.code, "stale_market_data")
                self.assertTrue(fresh.halted)

        weekend = KillSwitchMonitor()
        self.assertIsNone(
            weekend.observe_as_of(
                _et(2024, 1, 5, 16, 0),
                _et(2024, 1, 8, 10, 30),
                "60",
                "monday-open",
            )
        )
        same_session = KillSwitchMonitor()
        stale_clock = same_session.observe_as_of(
            _et(2024, 1, 8, 10, 30),
            _et(2024, 1, 8, 13, 30),
            "60",
            "same-session",
        )
        self.assertEqual(stale_clock.code, "stale_market_data")

    def test_slippage_above_half_percent_halts_and_exact_cap_does_not(self):
        monitor = KillSwitchMonitor()
        self.assertIsNone(monitor.observe_slippage(0.5, "t"))
        self.assertFalse(monitor.halted)
        event = monitor.observe_slippage(0.5001, "t2")
        self.assertEqual(event.code, "slippage")
        self.assertTrue(monitor.halted)


class PaperRunnerGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.journal = Path(self._tmp.name) / "journal.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def test_runner_rejects_live_hooks_and_later_stages(self):
        self.assertEqual(CURRENT_PROMOTION_STAGE, 1)
        self.assertEqual(len(PROMOTION_LADDER), 5)
        self.assertTrue(all(step["live_orders"] is False for step in PROMOTION_LADDER))
        with self.assertRaises(Stage1BoundaryError):
            PaperRunner(stage=2, config=PaperConfig(journal_path=self.journal))
        with self.assertRaises(Stage1BoundaryError):
            PaperRunner(broker=object(), config=PaperConfig(journal_path=self.journal))

    def test_package_source_does_not_import_live_execution(self):
        forbidden = (
            "nasdaq_auto_trader.engine",
            "nasdaq_auto_trader.brokers",
            "nasdaq_auto_trader.live_canary",
            "nasdaq_auto_trader.sell_monitor",
            "nasdaq_auto_trader.execution",
        )
        package = ROOT / "nasdaq_auto_trader" / "ai_agent_lens"
        for path in package.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in forbidden:
                    self.fail(f"{path.name} imports {node.module}")
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                    self.assertFalse(any(name in forbidden for name in names))

    def test_slippage_kill_switch_blocks_the_entry_and_is_journaled(self):
        bars = [_bar("2024-01-02T00:00:00Z", 99.8, 100.4, 99.5, 100)]
        report = PaperRunner(
            PaperConfig(timeframe="D", slippage_pct=0.6, journal_path=self.journal)
        ).run(bars, packets=[_approved_packet()])
        self.assertEqual(report.trades, 0)
        self.assertEqual(report.submitted_orders, 0)
        self.assertFalse(report.live_trading_touched)
        self.assertEqual(report.kill_switch_events[0]["code"], "slippage")
        records = TradeJournal(self.journal).read_records()
        self.assertTrue(any(record["type"] == "kill_switch_halt" for record in records))
        evaluation = next(record for record in records if record["type"] == "setup_evaluation")
        self.assertEqual(evaluation["rejection_reason"], "slippage")
        self.assertEqual(evaluation["debate_verdict"], "APPROVE")
        self.assertIn("bull", evaluation)
        self.assertIn("bear", evaluation)
        self.assertFalse(evaluation["submitted_order"])

    def test_stale_data_halts_entries(self):
        bars = [
            _bar("2024-01-01T00:00:00Z", 100, 101, 99, 100),
            _bar("2024-01-10T00:00:00Z", 100, 101, 99, 100),
        ]
        packets = [_approved_packet(event="BAR_CLOSE"), _approved_packet()]
        report = PaperRunner(
            PaperConfig(timeframe="D", journal_path=self.journal)
        ).run(bars, packets=packets)
        self.assertEqual(report.trades, 0)
        self.assertEqual(report.kill_switch_events[0]["code"], "stale_market_data")
        self.assertGreaterEqual(report.halt_rejections, 1)

    def test_daily_loss_limit_halts_further_entries(self):
        bars = [
            _bar("2024-01-02T00:00:00Z", 99.8, 100.5, 99.4, 100),
            _bar("2024-01-03T00:00:00Z", 90, 91, 89, 90),
            _bar("2024-01-04T00:00:00Z", 90, 92, 89, 91),
        ]
        packets = [
            _approved_packet(),
            _approved_packet(event="BAR_CLOSE"),
            _approved_packet(),
        ]
        report = PaperRunner(
            PaperConfig(timeframe="D", journal_path=self.journal)
        ).run(bars, packets=packets)
        self.assertEqual(report.trades, 1)
        self.assertEqual(report.losses, 1)
        self.assertLess(report.realized_pnl, 0)
        self.assertEqual(report.kill_switch_events[0]["code"], "daily_loss_limit")
        self.assertEqual(report.halt_rejections, 1)
        self.assertEqual(report.open_positions, 0)

    def test_three_losses_halt_the_fourth_entry(self):
        bars = []
        packets = []
        day = datetime(2024, 1, 2, tzinfo=timezone.utc)
        for trade in range(4):
            entry_day = (day + timedelta(days=trade * 2)).strftime("%Y-%m-%dT00:00:00Z")
            exit_day = (day + timedelta(days=trade * 2 + 1)).strftime("%Y-%m-%dT00:00:00Z")
            bars.append(_bar(entry_day, 99.8, 100.4, 99.5, 100))
            packets.append(_approved_packet())
            if trade < 3:
                bars.append(_bar(exit_day, 99.2, 99.4, 97.5, 98.2))
                packets.append(_approved_packet(event="BAR_CLOSE"))
        report = PaperRunner(
            PaperConfig(timeframe="D", journal_path=self.journal, risk_fraction=0.01)
        ).run(bars, packets=packets)
        self.assertEqual(report.trades, 3)
        self.assertEqual(report.losses, 3)
        self.assertEqual(report.kill_switch_events[0]["code"], "consecutive_losses")
        self.assertEqual(report.halt_rejections, 1)
        records = TradeJournal(self.journal).read_records()
        self.assertTrue(any(record["type"] == "simulated_trade" for record in records))
        self.assertTrue(all(record["submitted_order"] is False for record in records))
        self.assertTrue(all(record["stage"] == 1 for record in records))

    def test_twenty_sessions_keep_entries_after_weekends(self):
        bars, sessions = _hourly_session_bars("2024-01-02", "2024-01-30")
        self.assertEqual(len(sessions), 20)
        breaks = [
            (sessions[index + 1][0] - sessions[index][0]).days
            for index in range(len(sessions) - 1)
        ]
        self.assertGreaterEqual(sum(gap >= 3 for gap in breaks), 2)
        session_days = [day for day, _, _ in sessions]
        self.assertTrue(any(day < date(2024, 1, 15) for day in session_days))
        self.assertTrue(any(day > date(2024, 1, 15) for day in session_days))
        self.assertNotIn(date(2024, 1, 15), session_days)
        post_weekend = next(
            sessions[index + 1]
            for index, gap in enumerate(breaks)
            if gap >= 3
        )
        entry_indexes = {sessions[2][1], post_weekend[1]}
        packets = [
            _approved_packet(event="LONG_SETUP" if index in entry_indexes else "BAR_CLOSE")
            for index in range(len(bars))
        ]
        report = PaperRunner(
            PaperConfig(timeframe="60", journal_path=self.journal)
        ).run(bars, packets=packets)
        self.assertFalse(
            any(event["code"] == "stale_market_data" for event in report.kill_switch_events)
        )
        self.assertEqual(report.halt_rejections, 0)
        records = TradeJournal(self.journal).read_records()
        entry_days = {
            eastern_session_date(parse_bar_time(record["timestamp"]))
            for record in records
            if record["type"] == "simulated_trade" and record["action"] == "entry"
        }
        self.assertIn(sessions[2][0].isoformat(), entry_days)
        self.assertIn(post_weekend[0].isoformat(), entry_days)
        self.assertGreater(post_weekend[0], sessions[1][0])

    def test_two_missing_bars_reject_later_entries(self):
        moments = [
            _et(2024, 1, 2, 10, 30),
            _et(2024, 1, 2, 11, 30),
            _et(2024, 1, 2, 14, 30),
            _et(2024, 1, 3, 10, 30),
        ]
        bars = [_flat_bar(moment) for moment in moments]
        packets = [_approved_packet(event="BAR_CLOSE") for _ in moments]
        packets[-1] = _approved_packet()
        report = PaperRunner(
            PaperConfig(timeframe="60", journal_path=self.journal)
        ).run(bars, packets=packets)
        self.assertEqual(report.kill_switch_events[0]["code"], "stale_market_data")
        self.assertGreaterEqual(report.halt_rejections, 1)
        self.assertEqual(report.trades, 0)
        self.assertEqual(report.open_positions, 0)
        records = TradeJournal(self.journal).read_records()
        self.assertFalse(
            any(
                record["type"] == "simulated_trade" and record["action"] == "entry"
                for record in records
            )
        )

    def test_missing_weekday_rejects_the_next_entry(self):
        moments = [
            _et(2024, 1, 5, 15, 30),
            _et(2024, 1, 5, 16, 0),
            _et(2024, 1, 9, 10, 30),
            _et(2024, 1, 9, 11, 30),
        ]
        bars = [_flat_bar(moment) for moment in moments]
        packets = [_approved_packet(event="BAR_CLOSE") for _ in moments]
        packets[-1] = _approved_packet()
        report = PaperRunner(
            PaperConfig(timeframe="60", journal_path=self.journal)
        ).run(bars, packets=packets)
        self.assertEqual(report.kill_switch_events[0]["code"], "stale_market_data")
        self.assertGreaterEqual(report.halt_rejections, 1)
        self.assertEqual(report.open_positions, 0)

    def test_daily_loss_limit_uses_the_eastern_session_date(self):
        bars = [
            _bar("2024-06-03T18:00:00Z", 99.9, 100.4, 99.6, 100.0),
            _bar("2024-06-03T20:00:00Z", 99.5, 100.0, 98.5, 99.0),
            _bar("2024-06-04T00:30:00Z", 99.9, 100.4, 99.6, 100.0),
            _bar("2024-06-04T02:00:00Z", 99.5, 100.0, 98.5, 99.0),
        ]
        trade = {
            "side": "LONG",
            "status": "ACTIVE",
            "entry": 100.0,
            "stop": 98.5,
            "target_1": 105.0,
            "target_2": 110.0,
            "bars_since_entry": 0,
        }
        packets = [
            _approved_packet(trade=trade),
            _approved_packet(event="BAR_CLOSE", trade=trade),
            _approved_packet(trade=trade),
            _approved_packet(event="BAR_CLOSE", trade=trade),
        ]
        self.assertEqual(eastern_session_date(parse_bar_time(bars[0].timestamp)), "2024-06-03")
        self.assertEqual(eastern_session_date(parse_bar_time(bars[2].timestamp)), "2024-06-03")
        self.assertNotEqual(
            parse_bar_time(bars[0].timestamp).date(),
            parse_bar_time(bars[2].timestamp).date(),
        )
        report = PaperRunner(
            PaperConfig(
                timeframe="D",
                risk_fraction=0.5,
                journal_path=self.journal,
            )
        ).run(bars, packets=packets)
        records = TradeJournal(self.journal).read_records()
        pnls = [
            record["pnl"]
            for record in records
            if record["type"] == "simulated_trade" and record["action"] == "exit"
        ]
        self.assertEqual(len(pnls), 2)
        self.assertLess(abs(pnls[0]) / 100_000 * 100, 2.0)
        self.assertLess(abs(pnls[1]) / (100_000 + pnls[0]) * 100, 2.0)
        self.assertGreaterEqual(abs(pnls[0] + pnls[1]) / 100_000 * 100, 2.0)
        self.assertEqual(report.kill_switch_events[0]["code"], "daily_loss_limit")
        self.assertEqual(report.kill_switch_events[0]["timestamp"], bars[3].timestamp)

    def test_first_bar_loss_draws_down_from_starting_cash(self):
        bars = [_bar("2024-01-02T00:00:00Z", 99.8, 100.4, 99.5, 100.0)]
        report = PaperRunner(
            PaperConfig(timeframe="D", slippage_pct=0.4, journal_path=self.journal)
        ).run(bars, packets=[_approved_packet()])
        self.assertLess(report.total_pnl, 0)
        self.assertGreater(report.max_drawdown, 0)
        self.assertGreater(report.max_drawdown_pct, 0)
        self.assertAlmostEqual(report.max_drawdown, -report.total_pnl, places=6)
        self.assertAlmostEqual(
            report.max_drawdown_pct,
            -report.total_pnl / 100_000 * 100,
            places=6,
        )

    def test_journal_rejects_a_path_inside_the_package(self):
        inside = ROOT / "nasdaq_auto_trader" / "ai_agent_lens" / "journal.jsonl"
        with self.assertRaises(JournalPathError):
            TradeJournal(inside)


class SampleBacktestSmokeTests(unittest.TestCase):
    def test_deterministic_sample_stays_paper_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "sample.jsonl"
            report = PaperRunner(
                PaperConfig(timeframe="60", htf_timeframe="240", journal_path=journal)
            ).run(deterministic_sample_bars(220))
        self.assertEqual(report.submitted_orders, 0)
        self.assertFalse(report.live_trading_touched)
        self.assertTrue(report.closed_bars_only)
        self.assertEqual(report.stage, 1)
        self.assertGreaterEqual(report.journal_records, 0)
        self.assertGreaterEqual(report.bars, 220)


if __name__ == "__main__":
    unittest.main()
