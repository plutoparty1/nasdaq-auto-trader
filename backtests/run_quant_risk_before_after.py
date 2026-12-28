#!/usr/bin/env python3
"""Causal before-vs-after replay for the three-pillar quant risk upgrade.

Signals use bars through t-1. Fills occur at the next session open with the
same commission and slippage on both books. Live order routes are not imported.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POCKET = ROOT / "pocket"
sys.path.insert(0, str(POCKET))

from nasdaq_auto_trader.ai_agent_lens.packet import AiAgentLens, LensConfig
from nasdaq_auto_trader.models import AccountSnapshot, Bar, Position, TradeDecision
from nasdaq_auto_trader.quant_risk.cost_edge import round_trip_cost_pct
from nasdaq_auto_trader.quant_risk.pipeline import (
    bull_bear_verdict,
    evaluate_entry_pipeline,
    filter_universe_for_verification,
)
from nasdaq_auto_trader.risk import RiskConfig, RiskManager
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig

UNIVERSE = (
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD", "AVGO", "NFLX",
    "INTC", "MU", "AMAT", "QCOM", "ADI", "CSCO", "PYPL", "SBUX", "QQQ", "COST",
)
CACHE = Path(__file__).resolve().parent / "cache"
COMMISSION = 0.0042
SLIPPAGE = 0.001
START = "2024-01-02"
END = "2026-12-24"
WARMUP_START = "2022-01-03"


@dataclass
class Book:
    name: str
    cash: float
    equity_start: float
    commission: float = COMMISSION
    slippage: float = SLIPPAGE
    positions: dict[str, dict] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    fees: float = 0.0
    equity_curve: list[float] = field(default_factory=list)
    peak: float = 0.0
    max_dd: float = 0.0

    def mark(self, prices: dict[str, float]) -> float:
        value = self.cash
        for symbol, pos in self.positions.items():
            value += pos["qty"] * prices.get(symbol, pos["entry"])
        self.equity_curve.append(value)
        self.peak = max(self.peak or value, value)
        if self.peak > 0:
            self.max_dd = max(self.max_dd, (self.peak - value) / self.peak)
        return value


def _yahoo(symbol: str) -> list[Bar]:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{symbol}.csv"
    if not path.exists():
        start = int(datetime.fromisoformat(WARMUP_START).replace(tzinfo=timezone.utc).timestamp())
        end = int(datetime.fromisoformat(END).replace(tzinfo=timezone.utc).timestamp()) + 86400
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            f"?period1={start}&period2={end}&interval=1d&events=div%2Csplit"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
        result = payload["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        rows = []
        for stamp, open_, high, low, close, volume in zip(
            result["timestamp"], quote["open"], quote["high"], quote["low"], quote["close"], quote["volume"]
        ):
            if None in (open_, high, low, close, volume) or min(open_, high, low, close) <= 0:
                continue
            day = datetime.fromtimestamp(stamp, tz=timezone.utc).date().isoformat()
            rows.append((day, open_, high, low, close, volume))
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["date", "open", "high", "low", "close", "volume"])
            writer.writerows(rows)
    bars = []
    with path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            bars.append(
                Bar(
                    symbol,
                    row["date"],
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                    float(row["volume"]),
                )
            )
    return bars


def load_universe() -> dict[str, list[Bar]]:
    data = {}
    for symbol in UNIVERSE:
        data[symbol] = _yahoo(symbol)
    return data


def precompute_lens(data: dict[str, list[Bar]]) -> dict[str, dict[str, dict]]:
    """Build one closed-bar packet series per symbol; index i uses bars[: i + 1]."""

    lens = AiAgentLens(LensConfig(chart_timeframe="D"))
    packets: dict[str, dict[str, dict]] = {}
    for symbol, bars in data.items():
        series = lens.packets(bars)
        packets[symbol] = {bars[index].timestamp: series[index] for index in range(len(series))}
    return packets


def _dates(data: dict[str, list[Bar]]) -> list[str]:
    common = None
    for bars in data.values():
        stamps = {bar.timestamp for bar in bars}
        common = stamps if common is None else common & stamps
    return sorted(day for day in (common or []) if START <= day <= END)


def _history(bars: list[Bar], day: str) -> list[Bar]:
    return [bar for bar in bars if bar.timestamp < day]


def _bar_on(bars: list[Bar], day: str) -> Bar | None:
    for bar in bars:
        if bar.timestamp == day:
            return bar
    return None


def _fill(price: float, side: str, slippage: float) -> float:
    return price * (1 + slippage) if side == "buy" else price * (1 - slippage)


def _charge(book: Book, notional: float) -> float:
    fee = notional * book.commission
    book.cash -= fee
    book.fees += fee
    return fee


def _close(book: Book, symbol: str, price: float, day: str, reason: str) -> None:
    pos = book.positions.pop(symbol)
    fill = _fill(price, "sell", book.slippage)
    notional = pos["qty"] * fill
    fee = notional * book.commission
    slip_cost = pos["qty"] * abs(fill - price)
    book.cash += notional - fee
    book.fees += fee + slip_cost + pos["entry_slip"]
    pnl = (fill - pos["entry"]) * pos["qty"] - fee - pos["entry_fee"]
    book.trades.append(
        {
            "symbol": symbol,
            "entry_day": pos["day"],
            "exit_day": day,
            "qty": pos["qty"],
            "entry": pos["entry"],
            "exit": fill,
            "pnl": pnl,
            "reason": reason,
        }
    )


def _maybe_exit(book: Book, data: dict[str, list[Bar]], day: str, strategy: TechnicalStrategy) -> None:
    for symbol in list(book.positions):
        bar = _bar_on(data[symbol], day)
        history = _history(data[symbol], day)
        if bar is None or not history:
            continue
        pos = book.positions[symbol]
        stop = pos["stop"]
        target = pos["target"]
        # Conservative: if both stop and target trade, assume the stop filled.
        if bar.low <= stop:
            _close(book, symbol, stop, day, "stop")
            continue
        if bar.high >= target:
            _close(book, symbol, target, day, "target")
            continue
        decision = strategy.decide(
            symbol,
            history,
            Position(symbol, pos["qty"], pos["entry"], pos["qty"] * history[-1].close),
        )
        if decision.action == "sell":
            _close(book, symbol, bar.open, day, "signal")


def _baseline_candidates(histories: dict[str, list[Bar]], limit: int = 8) -> list[str]:
    ranked = sorted(
        histories,
        key=lambda symbol: (
            -(histories[symbol][-1].close * histories[symbol][-1].volume),
            symbol,
        ),
    )
    return ranked[:limit]


def run_book(
    data: dict[str, list[Bar]],
    days: list[str],
    *,
    upgraded: bool,
    equity: float,
    lens_packets: dict[str, dict[str, dict]] | None = None,
    max_positions: int = 2,
) -> Book:
    strategy_cfg = StrategyConfig(
        use_regime_filter=True,
        stop_loss_pct=0.07,
        take_profit_pct=0.18,
        quant_risk_upgrade_enabled=upgraded,
        quant_risk_commission_rate=COMMISSION,
        quant_risk_slippage_rate=SLIPPAGE,
        # Lens verdicts are applied from the precomputed closed-bar packets below.
        quant_risk_require_bull_bear=False,
        quant_risk_max_position_weight=0.35 if equity < 1000 else 0.10,
        quant_risk_min_adv_dollar=1_000_000.0,
    )
    strategy = TechnicalStrategy(strategy_cfg)
    risk = RiskManager(
        RiskConfig(
            integer_quantity_enabled=True,
            max_position_pct=strategy_cfg.quant_risk_max_position_weight,
            min_cash_buffer_pct=0.05,
            min_order_notional=0.0,
            risk_per_trade_pct=0.01,
            estimated_roundtrip_cost_pct=round_trip_cost_pct(COMMISSION, SLIPPAGE),
            allow_additional_buy=False,
        )
    )
    book = Book("upgraded" if upgraded else "baseline", equity, equity)
    for day in days:
        _maybe_exit(book, data, day, strategy)
        opens = {}
        histories = {}
        for symbol, bars in data.items():
            bar = _bar_on(bars, day)
            hist = _history(bars, day)
            if bar is None or len(hist) < 200:
                continue
            opens[symbol] = bar.open
            histories[symbol] = hist
        equity_now = book.mark({symbol: opens.get(symbol, 0.0) or 0.0 for symbol in book.positions} or opens)
        if len(book.positions) >= max_positions:
            continue
        if upgraded:
            screen = filter_universe_for_verification(histories, strategy_cfg)
            candidates = list(screen.selected) if screen is not None else []
        else:
            candidates = _baseline_candidates(histories)
        for symbol in candidates:
            if symbol in book.positions or len(book.positions) >= max_positions:
                continue
            hist = histories[symbol]
            decision = strategy.decide(symbol, hist, None)
            if decision.action != "buy":
                continue
            fill = _fill(opens[symbol], "buy", SLIPPAGE)
            stop_distance = fill * strategy_cfg.stop_loss_pct
            if upgraded:
                packet = None
                if lens_packets is not None:
                    packet = lens_packets.get(symbol, {}).get(hist[-1].timestamp)
                    _, lens_reason = bull_bear_verdict(hist, packet=packet)
                    if lens_reason:
                        continue
                gate = evaluate_entry_pipeline(
                    symbol=symbol,
                    bars=hist,
                    price=fill,
                    equity=equity_now,
                    cash=book.cash,
                    stop_distance=stop_distance,
                    strategy=replace(strategy_cfg, quant_risk_require_bull_bear=False),
                    universe=screen,
                )
                if not gate.allowed or gate.size is None:
                    continue
                qty = gate.size.quantity
                if packet is not None:
                    debate, _ = bull_bear_verdict(hist, packet=packet)
                    if debate is not None and debate.verdict == "REDUCE_SIZE":
                        qty = qty // 2
                        if qty < 1:
                            continue
            else:
                order = risk.build_order(
                    TradeDecision(symbol, "buy", decision.score, fill, decision.reasons, stop_distance),
                    AccountSnapshot(book.cash, equity_now, book.cash),
                    None,
                    fill,
                )
                qty = int(order.qty or 0) if order is not None else 0
            if qty < 1:
                continue
            notional = qty * fill
            fee = notional * COMMISSION
            slip_cost = qty * abs(fill - opens[symbol])
            if notional + fee > book.cash:
                continue
            book.cash -= notional + fee
            book.fees += fee + slip_cost
            book.positions[symbol] = {
                "qty": qty,
                "entry": fill,
                "day": day,
                "stop": fill * (1 - strategy_cfg.stop_loss_pct),
                "target": fill * (1 + strategy_cfg.take_profit_pct),
                "entry_fee": fee,
                "entry_slip": slip_cost,
            }
    # Flatten leftovers on the last available close so PnL is complete.
    if days:
        last = days[-1]
        for symbol in list(book.positions):
            bar = _bar_on(data[symbol], last)
            if bar is not None:
                _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: (_bar_on(data[symbol], last).close if _bar_on(data[symbol], last) else 0.0) for symbol in data})
    return book


def summarize(book: Book) -> dict:
    wins = [trade for trade in book.trades if trade["pnl"] > 0]
    losses = [trade for trade in book.trades if trade["pnl"] <= 0]
    gross_win = sum(trade["pnl"] for trade in wins)
    gross_loss = abs(sum(trade["pnl"] for trade in losses))
    net = (book.equity_curve[-1] if book.equity_curve else book.cash) - book.equity_start
    count = len(book.trades)
    return {
        "net_pnl_usd": round(net, 2),
        "net_pnl_pct": round(100.0 * net / book.equity_start, 4),
        "total_fees_slippage_usd": round(book.fees, 2),
        "win_rate_pct": round(100.0 * len(wins) / count, 2) if count else 0.0,
        "trade_count": count,
        "max_drawdown_pct": round(100.0 * book.max_dd, 4),
        "profit_factor": None if gross_loss == 0 else round(gross_win / gross_loss, 4),
        "expectancy_usd": round(sum(trade["pnl"] for trade in book.trades) / count, 4) if count else 0.0,
        "ending_equity": round(book.equity_curve[-1] if book.equity_curve else book.cash, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--equity", type=float, action="append")
    parser.add_argument("--out", type=Path, default=ROOT / "backtests" / "quant_risk_before_after.json")
    args = parser.parse_args()
    equities = args.equity or [10_000.0, 500.0, 135.0]
    data = load_universe()
    days = _dates(data)
    lens_packets = precompute_lens(data)
    report = {
        "date_range": {"start": START, "end": END, "warmup_start": WARMUP_START},
        "universe": list(UNIVERSE),
        "sessions": len(days),
        "assumptions": {
            "commission_one_way": COMMISSION,
            "slippage_one_way": SLIPPAGE,
            "round_trip_cost_pct": round_trip_cost_pct(COMMISSION, SLIPPAGE),
            "signal_bars": "<= t-1",
            "fill": "next session open",
            "stop_target_priority": "stop_first_if_both_trade",
            "integer_shares": True,
            "live_orders": False,
        },
        "results": {},
        "caveats": [
            "Daily bars cannot reconstruct intraday queue position or exact KIS fees.",
            "Yahoo adjusted chart closes are a public proxy, not the broker tape.",
            "Bull vs Bear uses the copied closed-bar lens; VETO removes the entry.",
            "Last-day flatten marks residual inventory; it is not a live liquidation.",
            "Past replay is not a forecast and is not permission to trade live.",
        ],
    }
    for equity in equities:
        baseline = summarize(run_book(data, days, upgraded=False, equity=equity))
        upgraded = summarize(run_book(data, days, upgraded=True, equity=equity, lens_packets=lens_packets))
        report["results"][str(int(equity) if equity.is_integer() else equity)] = {
            "baseline": baseline,
            "upgraded": upgraded,
        }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
