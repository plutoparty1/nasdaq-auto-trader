"""Stage-1 paper and backtest runner for AI Agent Lens.

The runner simulates entries and exits from closed bars. It has no broker,
credential, or live-order parameter. Promotion stage 2 and later are rejected.
A hard kill-switch stops new entries and writes an explicit halt to the journal.
Open paper positions can still be closed so the simulated book stays complete.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..models import Bar
from .clock import eastern_session_date, parse_bar_time
from .debate import DebateResult, LensReviewer, verify_setup
from .guards import HaltEvent, KillSwitchMonitor
from .journal import TradeJournal
from .packet import (
    SCHEMA,
    AiAgentLens,
    LensConfig,
    aggregate_higher_timeframe,
)


CURRENT_PROMOTION_STAGE = 1
PROMOTION_LADDER = (
    {
        "stage": 1,
        "name": "paper_backtest",
        "enabled": True,
        "live_orders": False,
        "summary": "Closed-bar paper and backtest validation only.",
    },
    {
        "stage": 2,
        "name": "shadow_dry_run",
        "enabled": False,
        "live_orders": False,
        "summary": "Decisions beside a live feed, still with no orders.",
    },
    {
        "stage": 3,
        "name": "micro_canary",
        "enabled": False,
        "live_orders": False,
        "summary": "Not enabled. Existing live-canary limits stay untouched.",
    },
    {
        "stage": 4,
        "name": "limited_live",
        "enabled": False,
        "live_orders": False,
        "summary": "Not enabled. No limited-live order path is wired here.",
    },
    {
        "stage": 5,
        "name": "production",
        "enabled": False,
        "live_orders": False,
        "summary": "Not enabled. This build cannot submit production orders.",
    },
)


class Stage1BoundaryError(RuntimeError):
    """Raised when stage-1 paper code is asked to leave the paper boundary."""


@dataclass(frozen=True, slots=True)
class PaperConfig:
    timeframe: str = "60"
    htf_timeframe: str = "240"
    starting_cash: float = 100_000.0
    risk_fraction: float = 0.01
    slippage_pct: float = 0.0
    exchange: str = "NASDAQ"
    journal_path: Path | None = None


@dataclass(frozen=True, slots=True)
class _Position:
    side: str
    qty: int
    entry: float
    stop: float
    target: float
    entry_index: int
    entry_time: str
    verdict: str


@dataclass(frozen=True, slots=True)
class PaperReport:
    stage: int
    symbol: str
    timeframe: str
    bars: int
    setups: int
    trades: int
    wins: int
    losses: int
    scratches: int
    open_positions: int
    win_rate: float | None
    realized_pnl: float
    ending_equity: float
    total_pnl: float
    max_drawdown: float
    max_drawdown_pct: float
    approve_count: int
    veto_count: int
    reduce_size_count: int
    halt_rejections: int
    kill_switch_events: tuple[dict[str, str | None], ...]
    journal_path: str
    journal_records: int
    submitted_orders: int
    live_trading_touched: bool
    closed_bars_only: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "bars": self.bars,
            "setups": self.setups,
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "scratches": self.scratches,
            "open_positions": self.open_positions,
            "win_rate": self.win_rate,
            "realized_pnl": self.realized_pnl,
            "ending_equity": self.ending_equity,
            "total_pnl": self.total_pnl,
            "max_drawdown": self.max_drawdown,
            "max_drawdown_pct": self.max_drawdown_pct,
            "approve_count": self.approve_count,
            "veto_count": self.veto_count,
            "reduce_size_count": self.reduce_size_count,
            "halt_rejections": self.halt_rejections,
            "kill_switch_events": [dict(event) for event in self.kill_switch_events],
            "journal_path": self.journal_path,
            "journal_records": self.journal_records,
            "submitted_orders": self.submitted_orders,
            "live_trading_touched": self.live_trading_touched,
            "closed_bars_only": self.closed_bars_only,
            "schema": SCHEMA,
        }


class PaperRunner:
    """Replay closed bars, debate each setup, and journal the paper book."""

    def __init__(
        self,
        config: PaperConfig | None = None,
        reviewer: LensReviewer | None = None,
        stage: int = CURRENT_PROMOTION_STAGE,
        **rejected: Any,
    ) -> None:
        if stage != 1 or CURRENT_PROMOTION_STAGE != 1:
            raise Stage1BoundaryError(
                "AI Agent Lens paper runner is hard-locked to promotion stage 1"
            )
        if any(step["live_orders"] for step in PROMOTION_LADDER):
            raise Stage1BoundaryError("promotion ladder must not enable live orders")
        if rejected:
            raise Stage1BoundaryError(
                "paper runner does not accept live execution hooks: "
                + ", ".join(sorted(rejected))
            )
        self.config = config or PaperConfig()
        if self.config.starting_cash <= 0 or not (0 < self.config.risk_fraction < 1):
            raise Stage1BoundaryError("paper cash and risk fraction must stay positive and unlevered")
        self.reviewer = reviewer
        self.journal = TradeJournal(self.config.journal_path)
        self.monitor = KillSwitchMonitor()
        self._halt_log: list[HaltEvent] = []

    def run(
        self,
        bars: Sequence[Bar],
        *,
        htf_bars: Sequence[Bar] | None = None,
        packets: Sequence[Mapping[str, Any]] | None = None,
        as_of: datetime | None = None,
    ) -> PaperReport:
        """Simulate the book. ``packets`` replays an already closed lens output."""

        series = list(bars)
        if not series:
            raise Stage1BoundaryError("paper run needs at least one closed bar")
        config = self.config
        lens = AiAgentLens(
            LensConfig(
                chart_timeframe=config.timeframe,
                htf_timeframe=config.htf_timeframe,
                exchange=config.exchange,
            )
        )
        higher = (
            list(htf_bars)
            if htf_bars is not None
            else aggregate_higher_timeframe(series, config.timeframe, config.htf_timeframe)
        )
        built = list(packets) if packets is not None else lens.packets(series, higher)
        if len(built) != len(series):
            raise Stage1BoundaryError("packet count must match the closed-bar count")
        self._preflight(series, as_of)
        return self._simulate(series, built)

    def _preflight(self, bars: Sequence[Bar], as_of: datetime | None) -> None:
        first = bars[0].timestamp
        self._emit(self.monitor.observe_slippage(self.config.slippage_pct, first))
        if as_of is not None:
            self._emit(
                self.monitor.observe_as_of(
                    parse_bar_time(bars[-1].timestamp),
                    as_of,
                    self.config.timeframe,
                    bars[-1].timestamp,
                )
            )

    def _simulate(
        self,
        bars: Sequence[Bar],
        packets: Sequence[Mapping[str, Any]],
    ) -> PaperReport:
        cash = self.config.starting_cash
        position: _Position | None = None
        previous_time: datetime | None = None
        last_close: float | None = None
        equity_curve: list[float] = []
        realized = 0.0
        wins = losses = scratches = 0
        setups = approve = veto = reduce = halt_rejections = 0
        for index, bar in enumerate(bars):
            current = parse_bar_time(bar.timestamp)
            day = eastern_session_date(current)
            if previous_time is not None:
                self._emit(
                    self.monitor.observe_bar_gap(
                        previous_time, current, self.config.timeframe, bar.timestamp
                    )
                )
            previous_time = current
            pre_equity = _mark(cash, position, last_close if last_close is not None else bar.open)
            self._emit(self.monitor.observe_equity(day, pre_equity, bar.timestamp))
            if position is not None and index > position.entry_index:
                exit_price = _exit_price(position, bar, self._slip())
                if exit_price is not None:
                    cash, pnl = _apply_exit(cash, position, exit_price)
                    realized += pnl
                    wins, losses, scratches = _tally(pnl, wins, losses, scratches)
                    self._journal_trade("exit", position, exit_price, bar, pnl)
                    self._emit(self.monitor.observe_closed_trade(pnl, bar.timestamp))
                    position = None
            post_equity = _mark(cash, position, bar.close)
            self._emit(self.monitor.observe_equity(day, post_equity, bar.timestamp))
            event = str(packets[index]["event"])
            if event in {"LONG_SETUP", "SHORT_SETUP"}:
                setups += 1
                if position is not None:
                    exit_price = _slip_price(position.side, bar.close, self._slip(), exit=True)
                    cash, pnl = _apply_exit(cash, position, exit_price)
                    realized += pnl
                    wins, losses, scratches = _tally(pnl, wins, losses, scratches)
                    self._journal_trade("exit", position, exit_price, bar, pnl, reason="replaced")
                    self._emit(self.monitor.observe_closed_trade(pnl, bar.timestamp))
                    position = None
                    self._emit(self.monitor.observe_equity(day, cash, bar.timestamp))
                debate = verify_setup(packets[index], self.reviewer)
                if debate.verdict == "APPROVE":
                    approve += 1
                elif debate.verdict == "REDUCE_SIZE":
                    reduce += 1
                else:
                    veto += 1
                opened = self._maybe_enter(index, bar, packets[index], debate, cash)
                if opened is None:
                    if self.monitor.halted:
                        halt_rejections += 1
                else:
                    position, cash = opened
            equity_curve.append(_mark(cash, position, bar.close))
            last_close = bar.close
        ending = equity_curve[-1] if equity_curve else cash
        # The peak starts at the cash the book was given. A loss that is
        # already present on the first mark still counts; seeding the peak
        # with that mark would report a flat drawdown.
        peak = self.config.starting_cash
        max_drawdown = 0.0
        max_drawdown_pct = 0.0
        for equity in equity_curve:
            peak = max(peak, equity)
            drawdown = peak - equity
            max_drawdown = max(max_drawdown, drawdown)
            if peak > 0:
                max_drawdown_pct = max(max_drawdown_pct, drawdown / peak * 100.0)
        closed = wins + losses + scratches
        symbol = bars[0].symbol
        return PaperReport(
            stage=1,
            symbol=symbol,
            timeframe=self.config.timeframe,
            bars=len(bars),
            setups=setups,
            trades=closed,
            wins=wins,
            losses=losses,
            scratches=scratches,
            open_positions=0 if position is None else 1,
            win_rate=(wins / closed) if closed else None,
            realized_pnl=realized,
            ending_equity=ending,
            total_pnl=ending - self.config.starting_cash,
            max_drawdown=max_drawdown,
            max_drawdown_pct=max_drawdown_pct,
            approve_count=approve,
            veto_count=veto,
            reduce_size_count=reduce,
            halt_rejections=halt_rejections,
            kill_switch_events=tuple(
                {"code": event.code, "detail": event.detail, "timestamp": event.timestamp}
                for event in self._halt_log
            ),
            journal_path=str(self.journal.path),
            journal_records=self.journal.records,
            submitted_orders=0,
            live_trading_touched=False,
            closed_bars_only=True,
        )

    def _maybe_enter(
        self,
        index: int,
        bar: Bar,
        packet: Mapping[str, Any],
        debate: DebateResult,
        cash: float,
    ) -> tuple[_Position, float] | None:
        rejection = _rejection(debate, self.monitor.halted, self._halt_log)
        if rejection is not None:
            self._journal_setup(bar, packet, debate, rejection, None)
            return None
        trade = packet["trade"]
        stop = trade.get("stop")
        target = trade.get("target_2")
        if stop is None or target is None:
            self._journal_setup(bar, packet, debate, "risk_map_unavailable", None)
            return None
        fill = _slip_price(str(packet["event"]), bar.close, self._slip(), exit=False)
        per_share = abs(fill - float(stop))
        if per_share <= 0 or (packet["event"] == "LONG_SETUP" and fill <= float(stop)):
            self._journal_setup(bar, packet, debate, "fill_through_stop", None)
            return None
        if packet["event"] == "SHORT_SETUP" and fill >= float(stop):
            self._journal_setup(bar, packet, debate, "fill_through_stop", None)
            return None
        equity = _mark(cash, None, bar.close)
        budget = equity * self.config.risk_fraction * debate.size_multiplier
        qty = int(budget // per_share)
        qty = min(qty, int(cash // fill)) if fill > 0 else 0
        if qty < 1:
            self._journal_setup(bar, packet, debate, "size_below_one_share", None)
            return None
        side = "LONG" if packet["event"] == "LONG_SETUP" else "SHORT"
        position = _Position(
            side=side,
            qty=qty,
            entry=fill,
            stop=float(stop),
            target=float(target),
            entry_index=index,
            entry_time=bar.timestamp,
            verdict=debate.verdict,
        )
        cash = _apply_entry(cash, position)
        self._journal_setup(bar, packet, debate, None, position)
        self._journal_trade("entry", position, fill, bar, None)
        return position, cash

    def _journal_setup(
        self,
        bar: Bar,
        packet: Mapping[str, Any],
        debate: DebateResult,
        rejection: str | None,
        position: _Position | None,
    ) -> None:
        self.journal.write(
            {
                "type": "setup_evaluation",
                "timestamp": bar.timestamp,
                "symbol": bar.symbol,
                "event": packet["event"],
                "state_code": packet.get("state_code"),
                "debate_verdict": debate.verdict,
                "reasons": list(debate.reasons),
                "rejection_reason": rejection,
                "execution": "simulated_entry" if position is not None else "rejected",
                "bull": {
                    "confidence": debate.bull.confidence,
                    "thesis": debate.bull.thesis,
                    "evidence": [item.code for item in debate.bull.evidence],
                },
                "bear": {
                    "confidence": debate.bear.confidence,
                    "thesis": debate.bear.thesis,
                    "evidence": [item.code for item in debate.bear.evidence],
                    "risk_flags": list(debate.bear.risk_flags),
                },
                "size_multiplier": debate.size_multiplier,
                "qty": None if position is None else position.qty,
            }
        )

    def _journal_trade(
        self,
        action: str,
        position: _Position,
        price: float,
        bar: Bar,
        pnl: float | None,
        reason: str | None = None,
    ) -> None:
        self.journal.write(
            {
                "type": "simulated_trade",
                "action": action,
                "timestamp": bar.timestamp,
                "symbol": bar.symbol,
                "side": position.side,
                "qty": position.qty,
                "price": price,
                "entry": position.entry,
                "stop": position.stop,
                "target": position.target,
                "verdict": position.verdict,
                "pnl": pnl,
                "reason": reason,
                "entry_time": position.entry_time,
            }
        )

    def _emit(self, event: HaltEvent | None) -> None:
        if event is None:
            return
        self._halt_log.append(event)
        self.journal.write(
            {
                "type": "kill_switch_halt",
                "code": event.code,
                "detail": event.detail,
                "timestamp": event.timestamp,
            }
        )

    def _slip(self) -> float:
        return self.config.slippage_pct / 100.0


def deterministic_sample_bars(count: int = 640, seed: int = 11) -> list[Bar]:
    """Build a reproducible hourly staircase with shallow dips after warmup."""

    rng = random.Random(seed)
    price = 100.0
    start = datetime(2024, 1, 2, 14, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for index in range(count):
        # A mild staircase so a fresh long cross can print while RSI is still
        # below the overbought veto. The dips are deep enough to reset the
        # score and shallow enough to avoid a one-way RSI near 100.
        cycle = index % 36
        if cycle < 22:
            drift = 0.045
        elif cycle < 30:
            drift = -0.07
        else:
            drift = 0.02
        shock = rng.uniform(-0.08, 0.08)
        open_ = price
        close = max(5.0, price + drift + shock)
        high = max(open_, close) + rng.uniform(0.01, 0.08)
        low = min(open_, close) - rng.uniform(0.01, 0.08)
        bullish = close >= open_
        base = rng.uniform(900.0, 1_300.0)
        volume = base * (1.8 if bullish and cycle < 22 else 0.9)
        price = close
        stamp = (start + timedelta(hours=index)).strftime("%Y-%m-%dT%H:%M:%SZ")
        bars.append(Bar("QQQ", stamp, open_, high, low, close, volume))
    return bars


def _rejection(
    debate: DebateResult,
    halted: bool,
    halts: Sequence[HaltEvent],
) -> str | None:
    if halted:
        return halts[-1].code if halts else "kill_switch"
    if debate.verdict == "VETO":
        return debate.reasons[0] if debate.reasons else "veto"
    return None


def _mark(cash: float, position: _Position | None, price: float) -> float:
    if position is None:
        return cash
    if position.side == "LONG":
        return cash + position.qty * price
    return cash - position.qty * price


def _apply_entry(cash: float, position: _Position) -> float:
    notional = position.qty * position.entry
    if position.side == "LONG":
        return cash - notional
    return cash + notional


def _apply_exit(cash: float, position: _Position, price: float) -> tuple[float, float]:
    if position.side == "LONG":
        pnl = (price - position.entry) * position.qty
        return cash + position.qty * price, pnl
    pnl = (position.entry - price) * position.qty
    return cash - position.qty * price, pnl


def _exit_price(position: _Position, bar: Bar, slip: float) -> float | None:
    if position.side == "LONG":
        if bar.low <= position.stop:
            raw = position.stop if bar.open > position.stop else bar.open
            return raw * (1.0 - slip)
        if bar.high >= position.target:
            return position.target * (1.0 - slip)
        return None
    if bar.high >= position.stop:
        raw = position.stop if bar.open < position.stop else bar.open
        return raw * (1.0 + slip)
    if bar.low <= position.target:
        return position.target * (1.0 + slip)
    return None


def _slip_price(side_or_event: str, price: float, slip: float, *, exit: bool) -> float:
    long_side = side_or_event in {"LONG", "LONG_SETUP"}
    if long_side:
        return price * (1.0 - slip) if exit else price * (1.0 + slip)
    return price * (1.0 + slip) if exit else price * (1.0 - slip)


def _tally(pnl: float, wins: int, losses: int, scratches: int) -> tuple[int, int, int]:
    if pnl > 0:
        return wins + 1, losses, scratches
    if pnl < 0:
        return wins, losses + 1, scratches
    return wins, losses, scratches + 1
