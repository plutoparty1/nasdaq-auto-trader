#!/usr/bin/env python3
"""Causal candidate research for PR #18 expectancy and small-account limits.

Signals, regime filters, ATR trails, and rankings use bars through t-1.
Fills occur at the next session open. Round-trip cost is 1.04%. Integer shares
only. Live order routes are not imported. Parameters are textbook defaults,
not a grid search.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POCKET = ROOT / "pocket"
sys.path.insert(0, str(POCKET))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from nasdaq_auto_trader.indicators import atr, sma
from nasdaq_auto_trader.models import Position
from nasdaq_auto_trader.quant_risk.cost_edge import round_trip_cost_pct
from nasdaq_auto_trader.quant_risk.pipeline import (
    bull_bear_verdict,
    evaluate_entry_pipeline,
    filter_universe_for_verification,
)
from nasdaq_auto_trader.strategy import TechnicalStrategy
from nasdaq_auto_trader.strategy_config import StrategyConfig
from run_quant_risk_before_after import (
    COMMISSION,
    END,
    SLIPPAGE,
    START,
    UNIVERSE,
    Book,
    _bar_on,
    _baseline_candidates,
    _charge,
    _close,
    _dates,
    _fill,
    _history,
    load_universe,
    precompute_lens,
    summarize,
)

IS_END = "2025-06-30"
OOS_START = "2025-07-01"
SPLITS = {
    "full": (START, END),
    "in_sample": (START, IS_END),
    "out_of_sample": (OOS_START, END),
    "y2024": ("2024-01-02", "2024-12-31"),
    "y2025": ("2025-01-02", "2025-12-31"),
    "y2026": ("2026-01-02", END),
}

# Liquid, historically low unit-price US ETFs. XLK is excluded from the $135
# book because its 2024-2026 median (~$127) cannot buy one share with fees.
SMALL_ETF_UNIVERSE = ("SCHB", "SCHG", "SCHD", "SPYM", "XLF", "XLE")
ETF_CORE_FEE = 0.0042  # same one-way commission as the research books
CATASTROPHE_STOP = 0.25
CHANDELIER_K = 3.0
ATR_PERIOD = 14
MIN_HOLD_SESSIONS = 5
REGIME_SMA = 200
STOCK_SMA = 50
FAST_SMA = 20
SLOW_SMA = 50


@dataclass(frozen=True)
class Variant:
    name: str
    market_regime: bool = False
    golden_cross: bool = False
    stock_sma50: bool = False
    stock_sma20_50: bool = False
    atr_trail: bool = False
    raise_take_profit: bool = False
    min_hold: bool = False
    disable_tight_trail: bool = False
    trail_only_exits: bool = False


VARIANTS = (
    Variant("pr18_baseline"),
    Variant("regime_qqq_sma200", market_regime=True),
    Variant("regime_qqq_sma50_gt_sma200", golden_cross=True),
    Variant("regime_both", market_regime=True, golden_cross=True),
    Variant("stock_close_gt_sma50", stock_sma50=True),
    Variant("stock_sma20_gt_sma50", stock_sma20_50=True),
    Variant("atr_trail_let_winners_run", atr_trail=True, raise_take_profit=True, disable_tight_trail=True),
    Variant(
        "combo_regime_trend_atr",
        market_regime=True,
        stock_sma50=True,
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        min_hold=True,
    ),
    Variant(
        "combo_full_textbook",
        market_regime=True,
        golden_cross=True,
        stock_sma50=True,
        stock_sma20_50=True,
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        min_hold=True,
    ),
    Variant(
        "trail_only_chandelier",
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        trail_only_exits=True,
    ),
    Variant(
        "trail_only_regime",
        market_regime=True,
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        trail_only_exits=True,
    ),
    Variant(
        "trail_only_regime_sma50",
        market_regime=True,
        stock_sma50=True,
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        trail_only_exits=True,
    ),
    Variant(
        "trail_only_sma50",
        stock_sma50=True,
        atr_trail=True,
        raise_take_profit=True,
        disable_tight_trail=True,
        trail_only_exits=True,
    ),
)


def _closes(bars) -> list[float]:
    return [bar.close for bar in bars]


def market_regime_ok(qqq_hist, *, require_close: bool, require_cross: bool) -> bool:
    closes = _closes(qqq_hist)
    if len(closes) < REGIME_SMA:
        return False
    if require_close and not (closes[-1] > sma(closes, REGIME_SMA)):
        return False
    if require_cross:
        if len(closes) < REGIME_SMA:
            return False
        if not (sma(closes, 50) > sma(closes, REGIME_SMA)):
            return False
    return True


def stock_trend_ok(hist, *, require_sma50: bool, require_cross: bool) -> bool:
    closes = _closes(hist)
    if require_sma50:
        if len(closes) < STOCK_SMA or not (closes[-1] > sma(closes, STOCK_SMA)):
            return False
    if require_cross:
        if len(closes) < SLOW_SMA or not (sma(closes, FAST_SMA) > sma(closes, SLOW_SMA)):
            return False
    return True


def chandelier_stop(entry: float, highest_close: float, atr_value: float, initial_stop: float) -> float:
    trail = highest_close - CHANDELIER_K * atr_value
    stop = max(initial_stop, trail)
    risk = entry - initial_stop
    if risk > 0 and highest_close >= entry + risk:
        stop = max(stop, entry)
    if risk > 0 and highest_close >= entry + 1.5 * risk:
        stop = max(stop, entry + 0.5 * risk)
    return stop


def _sessions_held(entry_day: str, day: str, days: list[str]) -> int:
    try:
        return days.index(day) - days.index(entry_day)
    except ValueError:
        return 0


def maybe_exit_variant(book: Book, data, day: str, strategy: TechnicalStrategy, variant: Variant, days: list[str]) -> None:
    for symbol in list(book.positions):
        bar = _bar_on(data[symbol], day)
        history = _history(data[symbol], day)
        if bar is None or not history:
            continue
        pos = book.positions[symbol]
        stop = pos["stop"]
        target = pos["target"]
        pos["highest_close"] = max(pos.get("highest_close", pos["entry"]), history[-1].close)
        if variant.atr_trail and len(history) >= ATR_PERIOD + 1:
            atr_value = atr(history, ATR_PERIOD)
            highest = pos.get("highest_close", pos["entry"])
            stop = chandelier_stop(pos["entry"], highest, atr_value, pos["initial_stop"])
            pos["stop"] = stop
        if bar.low <= stop:
            _close(book, symbol, stop, day, "stop")
            continue
        if (not variant.raise_take_profit) and bar.high >= target:
            _close(book, symbol, target, day, "target")
            continue
        if variant.trail_only_exits:
            continue
        held = _sessions_held(pos["day"], day, days)
        if variant.min_hold and held < MIN_HOLD_SESSIONS:
            continue
        decision = strategy.decide(
            symbol,
            history,
            Position(symbol, pos["qty"], pos["entry"], pos["qty"] * history[-1].close),
        )
        if decision.action == "sell":
            _close(book, symbol, bar.open, day, "signal")
            continue


def run_variant_book(
    data,
    days: list[str],
    *,
    equity: float,
    lens_packets,
    variant: Variant,
    qqq_bars,
    max_positions: int = 2,
) -> Book:
    take_profit = 10.0 if variant.raise_take_profit else 0.18
    strategy_cfg = StrategyConfig(
        use_regime_filter=True,
        stop_loss_pct=0.07,
        take_profit_pct=take_profit if variant.raise_take_profit else 0.18,
        trailing_stop_enabled=not variant.disable_tight_trail,
        quant_risk_upgrade_enabled=True,
        quant_risk_commission_rate=COMMISSION,
        quant_risk_slippage_rate=SLIPPAGE,
        quant_risk_require_bull_bear=False,
        quant_risk_max_position_weight=0.35 if equity < 1000 else 0.10,
        quant_risk_min_adv_dollar=1_000_000.0,
    )
    strategy = TechnicalStrategy(strategy_cfg)
    book = Book(variant.name, equity, equity)
    qqq_by_day = {bar.timestamp: i for i, bar in enumerate(qqq_bars)}
    for day in days:
        maybe_exit_variant(book, data, day, strategy, variant, days)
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
        qqq_hist = [bar for bar in qqq_bars if bar.timestamp < day]
        if variant.market_regime or variant.golden_cross:
            if not market_regime_ok(
                qqq_hist, require_close=variant.market_regime, require_cross=variant.golden_cross
            ):
                continue
        screen = filter_universe_for_verification(histories, strategy_cfg)
        candidates = list(screen.selected) if screen is not None else []
        for symbol in candidates:
            if symbol in book.positions or len(book.positions) >= max_positions:
                continue
            hist = histories[symbol]
            if not stock_trend_ok(hist, require_sma50=variant.stock_sma50, require_cross=variant.stock_sma20_50):
                continue
            decision = strategy.decide(symbol, hist, None)
            if decision.action != "buy":
                continue
            fill = _fill(opens[symbol], "buy", SLIPPAGE)
            stop_distance = fill * strategy_cfg.stop_loss_pct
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
            if qty < 1:
                continue
            notional = qty * fill
            fee = notional * COMMISSION
            slip_cost = qty * abs(fill - opens[symbol])
            if notional + fee > book.cash:
                continue
            book.cash -= notional + fee
            book.fees += fee + slip_cost
            initial_stop = fill * (1 - strategy_cfg.stop_loss_pct)
            book.positions[symbol] = {
                "qty": qty,
                "entry": fill,
                "day": day,
                "stop": initial_stop,
                "initial_stop": initial_stop,
                "target": fill * (1 + (0.18 if not variant.raise_take_profit else 10.0)),
                "entry_fee": fee,
                "entry_slip": slip_cost,
                "highest_close": fill,
            }
    if days:
        last = days[-1]
        for symbol in list(book.positions):
            bar = _bar_on(data[symbol], last)
            if bar is not None:
                _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: (_bar_on(data[symbol], last).close if _bar_on(data[symbol], last) else 0.0) for symbol in data})
    return book


def _month_key(day: str) -> str:
    return day[:7]


def run_etf_buy_hold(bars, days: list[str], equity: float, symbol: str) -> Book:
    book = Book(f"bh_{symbol}", equity, equity)
    bought = False
    by_day = {bar.timestamp: bar for bar in bars}
    for day in days:
        bar = by_day.get(day)
        if bar is None:
            continue
        if not bought:
            fill = _fill(bar.open, "buy", SLIPPAGE)
            unit = fill * (1 + COMMISSION)
            qty = int(book.cash // unit)
            if qty >= 1:
                notional = qty * fill
                fee = notional * COMMISSION
                slip_cost = qty * abs(fill - bar.open)
                book.cash -= notional + fee
                book.fees += fee + slip_cost
                book.positions[symbol] = {
                    "qty": qty,
                    "entry": fill,
                    "day": day,
                    "stop": 0.0,
                    "target": 1e18,
                    "entry_fee": fee,
                    "entry_slip": slip_cost,
                }
                bought = True
        mark_px = bar.open if symbol in book.positions else bar.open
        book.mark({symbol: mark_px} if book.positions else {})
    if days and symbol in book.positions:
        last = days[-1]
        bar = by_day.get(last)
        if bar is not None:
            _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: by_day[last].close} if last in by_day else {})
    elif days:
        book.mark({})
    return book


def run_small_etf_core(
    etf_data,
    qqq_bars,
    days: list[str],
    equity: float,
    *,
    regime: bool,
    rotate: bool,
    catastrophe: bool,
) -> Book:
    """Low-turnover ETF core: monthly cadence, optional QQQ SMA200, optional rotation."""

    book = Book("small_etf_core", equity, equity)
    last_month = None
    orders_this_month = 0
    cooldown_until = None
    universe = [symbol for symbol in SMALL_ETF_UNIVERSE if symbol in etf_data]
    for day in days:
        month = _month_key(day)
        if month != last_month:
            last_month = month
            orders_this_month = 0
        qqq_hist = [bar for bar in qqq_bars if bar.timestamp < day]
        regime_on = True
        if regime:
            regime_on = market_regime_ok(qqq_hist, require_close=True, require_cross=False)

        # Mark and protective exits first, using t-1 closes for regime and stops.
        for symbol in list(book.positions):
            bar = _bar_on(etf_data[symbol], day)
            hist = _history(etf_data[symbol], day)
            if bar is None or not hist:
                continue
            pos = book.positions[symbol]
            if catastrophe and bar.low <= pos["entry"] * (1 - CATASTROPHE_STOP):
                _close(book, symbol, pos["entry"] * (1 - CATASTROPHE_STOP), day, "catastrophe")
                cooldown_until = day
                orders_this_month += 1
                continue
            if regime and not regime_on:
                _close(book, symbol, bar.open, day, "regime_off")
                cooldown_until = day
                orders_this_month += 1

        opens = {}
        histories = {}
        for symbol in universe:
            bar = _bar_on(etf_data[symbol], day)
            hist = _history(etf_data[symbol], day)
            if bar is None or len(hist) < 200:
                continue
            opens[symbol] = bar.open
            histories[symbol] = hist
        book.mark({symbol: opens.get(symbol, 0.0) or 0.0 for symbol in book.positions} or opens)

        if book.positions:
            if rotate and regime_on and orders_this_month < 2:
                held = next(iter(book.positions))
                ranked = _rank_etfs(histories)
                if ranked and ranked[0] != held and ranked[0] in opens:
                    bar = _bar_on(etf_data[held], day)
                    if bar is not None:
                        _close(book, held, bar.open, day, "rotate")
                        orders_this_month += 1
            else:
                continue

        if book.positions:
            continue
        if not regime_on:
            continue
        if orders_this_month >= 2:
            continue
        if cooldown_until is not None:
            # 30 calendar-day reentry cooldown, matching etf_core_mode.
            from datetime import date
            if (date.fromisoformat(day) - date.fromisoformat(cooldown_until)).days < 30:
                continue

        pick = None
        if rotate:
            ranked = _rank_etfs(histories)
            pick = ranked[0] if ranked else None
        else:
            # Prefer the cheapest liquid broad ETF that still fits integer shares.
            for symbol in ("SCHB", "SCHG", "SPYM", "SCHD"):
                if symbol in histories:
                    pick = symbol
                    break
        if pick is None or pick not in opens:
            continue
        fill = _fill(opens[pick], "buy", SLIPPAGE)
        unit = fill * (1 + COMMISSION)
        spendable = book.cash * 0.98
        qty = int(spendable // unit)
        if qty < 1 and book.cash >= unit:
            qty = 1
        if qty < 1:
            continue
        notional = qty * fill
        fee = notional * COMMISSION
        if notional + fee > book.cash:
            continue
        slip_cost = qty * abs(fill - opens[pick])
        book.cash -= notional + fee
        book.fees += fee + slip_cost
        book.positions[pick] = {
            "qty": qty,
            "entry": fill,
            "day": day,
            "stop": fill * (1 - CATASTROPHE_STOP),
            "target": 1e18,
            "entry_fee": fee,
            "entry_slip": slip_cost,
        }
        orders_this_month += 1

    if days:
        last = days[-1]
        for symbol in list(book.positions):
            bar = _bar_on(etf_data[symbol], last)
            if bar is not None:
                _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: (_bar_on(etf_data[symbol], last).close if _bar_on(etf_data[symbol], last) else 0.0) for symbol in universe})
    return book


def _rank_etfs(histories) -> list[str]:
    scored = []
    for symbol, hist in histories.items():
        closes = _closes(hist)
        if len(closes) < 64:
            continue
        if not (closes[-1] > sma(closes, 50)):
            continue
        mom = closes[-1] / closes[-64] - 1.0
        scored.append((mom, symbol))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [symbol for _, symbol in scored]


def load_etf_universe():
    from run_quant_risk_before_after import _yahoo

    data = {}
    for symbol in SMALL_ETF_UNIVERSE:
        data[symbol] = _yahoo(symbol)
    return data


def split_days(all_days: list[str], start: str, end: str) -> list[str]:
    return [day for day in all_days if start <= day <= end]


def main() -> int:
    stock = load_universe()
    etfs = load_etf_universe()
    all_days = _dates(stock)
    print("precomputing lens packets...", flush=True)
    lens_packets = precompute_lens(stock)
    qqq_bars = stock["QQQ"]
    report = {
        "assumptions": {
            "commission_one_way": COMMISSION,
            "slippage_one_way": SLIPPAGE,
            "round_trip_cost_pct": round_trip_cost_pct(COMMISSION, SLIPPAGE),
            "signal_bars": "<= t-1",
            "fill": "next session open",
            "integer_shares": True,
            "live_orders": False,
            "parameters": "textbook defaults, no grid search",
        },
        "problem1": {},
        "problem2": {},
    }

    print("=== Problem 1: $10,000 variants ===", flush=True)
    for variant in VARIANTS:
        report["problem1"][variant.name] = {}
        for split, (start, end) in SPLITS.items():
            days = split_days(all_days, start, end)
            book = run_variant_book(
                stock, days, equity=10_000.0, lens_packets=lens_packets, variant=variant, qqq_bars=qqq_bars
            )
            metrics = summarize(book)
            report["problem1"][variant.name][split] = metrics
            print(f"{variant.name:32} {split:14} {metrics}", flush=True)

    print("=== Problem 2: small accounts ===", flush=True)
    # Align ETF calendar with stock sessions used above.
    etf_days_all = _dates({**stock, **etfs})
    for equity in (135.0, 500.0):
        key = str(int(equity))
        report["problem2"][key] = {}
        # PR18 baseline on the original 20-stock universe.
        pr18 = Variant("pr18_baseline")
        report["problem2"][key]["pr18_baseline"] = {}
        for split, (start, end) in SPLITS.items():
            days = split_days(all_days, start, end)
            book = run_variant_book(
                stock, days, equity=equity, lens_packets=lens_packets, variant=pr18, qqq_bars=qqq_bars
            )
            report["problem2"][key]["pr18_baseline"][split] = summarize(book)

        books = {
            "bh_schg": lambda days, eq: run_etf_buy_hold(etfs["SCHG"], days, eq, "SCHG"),
            "bh_spym": lambda days, eq: run_etf_buy_hold(etfs["SPYM"], days, eq, "SPYM"),
            "bh_schb": lambda days, eq: run_etf_buy_hold(etfs["SCHB"], days, eq, "SCHB"),
            "etf_hold_schb": lambda days, eq: run_small_etf_core(etfs, qqq_bars, days, eq, regime=False, rotate=False, catastrophe=True),
            "etf_regime_schb": lambda days, eq: run_small_etf_core(etfs, qqq_bars, days, eq, regime=True, rotate=False, catastrophe=True),
            "etf_regime_rotate": lambda days, eq: run_small_etf_core(etfs, qqq_bars, days, eq, regime=True, rotate=True, catastrophe=True),
        }
        for name, runner in books.items():
            report["problem2"][key][name] = {}
            for split, (start, end) in SPLITS.items():
                days = split_days(etf_days_all, start, end)
                metrics = summarize(runner(days, equity))
                report["problem2"][key][name][split] = metrics
                print(f"${key} {name:20} {split:14} {metrics}", flush=True)
        for split, metrics in report["problem2"][key]["pr18_baseline"].items():
            print(f"${key} {'pr18_baseline':20} {split:14} {metrics}", flush=True)

    out = ROOT / "backtests" / "expectancy_small_account_research.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
