#!/usr/bin/env python3
"""Before/after replay for chandelier exits and the small-account ETF tier.

Signals, ATR trails, and rankings use bars through t-1. Fills occur at the next
session open. Round-trip cost is 1.04%. Integer shares only. Live orders are
not imported.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POCKET = ROOT / "pocket"
sys.path.insert(0, str(POCKET))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from nasdaq_auto_trader.indicators import atr
from nasdaq_auto_trader.models import Position
from nasdaq_auto_trader.quant_risk.account_tier import pick_small_tier_etf, size_small_tier_etf
from nasdaq_auto_trader.quant_risk.atr_trail import chandelier_stop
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
    _close,
    _dates,
    _fill,
    _history,
    _yahoo,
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
SMALL_ETFS = ("SCHB", "SCHG", "SCHD", "SPYM", "XLF", "XLE")
CATASTROPHE = 0.25


def split_days(days: list[str], start: str, end: str) -> list[str]:
    return [day for day in days if start <= day <= end]


def run_pr18_book(data, days, *, equity, lens_packets, chandelier: bool) -> Book:
    strategy_cfg = StrategyConfig(
        use_regime_filter=True,
        stop_loss_pct=0.07,
        take_profit_pct=1.0 if chandelier else 0.18,
        trailing_stop_enabled=not chandelier,
        quant_risk_upgrade_enabled=True,
        quant_risk_chandelier_exit_enabled=chandelier,
        quant_risk_commission_rate=COMMISSION,
        quant_risk_slippage_rate=SLIPPAGE,
        quant_risk_require_bull_bear=False,
        quant_risk_max_position_weight=0.35 if equity < 1000 else 0.10,
        quant_risk_min_adv_dollar=1_000_000.0,
    )
    strategy = TechnicalStrategy(strategy_cfg)
    book = Book("after" if chandelier else "pr18", equity, equity)
    all_days = days
    for day in days:
        for symbol in list(book.positions):
            bar = _bar_on(data[symbol], day)
            history = _history(data[symbol], day)
            if bar is None or not history:
                continue
            pos = book.positions[symbol]
            pos["highest_close"] = max(pos.get("highest_close", pos["entry"]), history[-1].close)
            stop = pos["stop"]
            if chandelier and len(history) >= 15:
                stop = chandelier_stop(
                    entry=pos["entry"],
                    highest_close_price=pos["highest_close"],
                    atr_value=atr(history, 14),
                    initial_stop=pos["initial_stop"],
                )
                pos["stop"] = stop
            if bar.low <= stop:
                _close(book, symbol, stop, day, "stop")
                continue
            if (not chandelier) and bar.high >= pos["target"]:
                _close(book, symbol, pos["target"], day, "target")
                continue
            if chandelier:
                continue
            decision = strategy.decide(
                symbol, history, Position(symbol, pos["qty"], pos["entry"], pos["qty"] * history[-1].close)
            )
            if decision.action == "sell":
                _close(book, symbol, bar.open, day, "signal")
        opens, histories = {}, {}
        for symbol, bars in data.items():
            bar = _bar_on(bars, day)
            hist = _history(bars, day)
            if bar is None or len(hist) < 200:
                continue
            opens[symbol] = bar.open
            histories[symbol] = hist
        equity_now = book.mark({symbol: opens.get(symbol, 0.0) or 0.0 for symbol in book.positions} or opens)
        if len(book.positions) >= 2:
            continue
        screen = filter_universe_for_verification(histories, strategy_cfg)
        candidates = list(screen.selected) if screen is not None else []
        for symbol in candidates:
            if symbol in book.positions or len(book.positions) >= 2:
                continue
            hist = histories[symbol]
            decision = strategy.decide(symbol, hist, None)
            if decision.action != "buy":
                continue
            fill = _fill(opens[symbol], "buy", SLIPPAGE)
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
                stop_distance=fill * strategy_cfg.stop_loss_pct,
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
            notional = qty * fill
            fee = notional * COMMISSION
            if notional + fee > book.cash:
                continue
            slip_cost = qty * abs(fill - opens[symbol])
            book.cash -= notional + fee
            book.fees += fee + slip_cost
            initial_stop = fill * (1 - strategy_cfg.stop_loss_pct)
            book.positions[symbol] = {
                "qty": qty,
                "entry": fill,
                "day": day,
                "stop": initial_stop,
                "initial_stop": initial_stop,
                "target": fill * (1.18 if not chandelier else 11.0),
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


def run_buy_hold(bars, days, equity, symbol) -> Book:
    book = Book(f"bh_{symbol}", equity, equity)
    by_day = {bar.timestamp: bar for bar in bars}
    bought = False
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
                    "qty": qty, "entry": fill, "day": day, "stop": 0.0, "target": 1e18,
                    "entry_fee": fee, "entry_slip": slip_cost,
                }
                bought = True
        book.mark({symbol: bar.open} if book.positions else {})
    if days and symbol in book.positions:
        last = days[-1]
        bar = by_day.get(last)
        if bar is not None:
            _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: by_day[last].close} if last in by_day else {})
    elif days:
        book.mark({})
    return book


def run_small_tier_hold(etf_data, days, equity) -> Book:
    book = Book("small_tier", equity, equity)
    bought = False
    held = None
    for day in days:
        if held and held in book.positions:
            bar = _bar_on(etf_data[held], day)
            if bar is not None and bar.low <= book.positions[held]["entry"] * (1 - CATASTROPHE):
                _close(book, held, book.positions[held]["entry"] * (1 - CATASTROPHE), day, "catastrophe")
                held = None
        prices = {}
        opens = {}
        for symbol in SMALL_ETFS:
            bar = _bar_on(etf_data[symbol], day)
            hist = _history(etf_data[symbol], day)
            if bar is None or not hist:
                continue
            opens[symbol] = bar.open
            prices[symbol] = hist[-1].close
        book.mark({symbol: opens.get(symbol, 0.0) or 0.0 for symbol in book.positions} or opens)
        if book.positions or bought:
            continue
        pick = pick_small_tier_etf(prices, book.cash, COMMISSION)
        if pick is None or pick not in opens:
            continue
        fill = _fill(opens[pick], "buy", SLIPPAGE)
        qty = size_small_tier_etf(price=fill, cash=book.cash, equity=equity, fee_rate=COMMISSION)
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
            "qty": qty, "entry": fill, "day": day, "stop": fill * (1 - CATASTROPHE),
            "target": 1e18, "entry_fee": fee, "entry_slip": slip_cost,
        }
        held = pick
        bought = True
    if days:
        last = days[-1]
        for symbol in list(book.positions):
            bar = _bar_on(etf_data[symbol], last)
            if bar is not None:
                _close(book, symbol, bar.close, last, "eod_flatten")
        book.mark({symbol: (_bar_on(etf_data[symbol], last).close if _bar_on(etf_data[symbol], last) else 0.0) for symbol in SMALL_ETFS})
    return book


def main() -> int:
    stock = load_universe()
    etfs = {symbol: _yahoo(symbol) for symbol in SMALL_ETFS}
    days = _dates(stock)
    print("precomputing lens packets...", flush=True)
    lens = precompute_lens(stock)
    report = {
        "assumptions": {
            "commission_one_way": COMMISSION,
            "slippage_one_way": SLIPPAGE,
            "round_trip_cost_pct": round_trip_cost_pct(COMMISSION, SLIPPAGE),
            "signal_bars": "<= t-1",
            "fill": "next session open",
            "integer_shares": True,
            "live_orders": False,
        },
        "problem1_10000": {},
        "problem2": {},
    }
    for split, (start, end) in SPLITS.items():
        window = split_days(days, start, end)
        before = summarize(run_pr18_book(stock, window, equity=10_000.0, lens_packets=lens, chandelier=False))
        after = summarize(run_pr18_book(stock, window, equity=10_000.0, lens_packets=lens, chandelier=True))
        report["problem1_10000"][split] = {"pr18": before, "chandelier": after}
        print(f"P1 {split} pr18={before} chandelier={after}", flush=True)
    etf_days = _dates({**{symbol: stock[symbol] for symbol in UNIVERSE}, **etfs})
    for equity in (135.0, 500.0):
        key = str(int(equity))
        report["problem2"][key] = {}
        for split, (start, end) in SPLITS.items():
            stock_window = split_days(days, start, end)
            etf_window = split_days(etf_days, start, end)
            report["problem2"][key][split] = {
                "pr18": summarize(run_pr18_book(stock, stock_window, equity=equity, lens_packets=lens, chandelier=False)),
                "small_tier": summarize(run_small_tier_hold(etfs, etf_window, equity)),
                "bh_schb": summarize(run_buy_hold(etfs["SCHB"], etf_window, equity, "SCHB")),
                "bh_spym": summarize(run_buy_hold(etfs["SPYM"], etf_window, equity, "SPYM")),
                "bh_schg": summarize(run_buy_hold(etfs["SCHG"], etf_window, equity, "SCHG")),
            }
            print(f"P2 ${key} {split} {report['problem2'][key][split]}", flush=True)
    out = ROOT / "backtests" / "expectancy_small_account.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
