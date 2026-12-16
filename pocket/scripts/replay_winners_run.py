"""Replay the pocket strategy before and after the winners-run profit exit.

Uses the existing Backtester, TechnicalStrategy and the settings map the
pocket engine applies. Prices are Yahoo Finance daily bars, split-adjusted.
The fixed stop is the same in both runs. Fees are 0.45% of notional per side.
"""
from __future__ import annotations

import json
import ssl
from dataclasses import replace
from datetime import UTC, datetime
from urllib.request import Request, urlopen

import certifi

from nasdaq_auto_trader.backtest import Backtester
from nasdaq_auto_trader.backtest_costs import BacktestCosts
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_runtime import apply_settings_to_app_config
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.models import Bar, Position, TradeDecision
from nasdaq_auto_trader.risk import RiskConfig, RiskManager
from nasdaq_auto_trader.strategy import TechnicalStrategy

# Names in the 2026-12-11 realized-P&L ledger. This is the account's traded
# set, not a point-in-time Nasdaq membership snapshot.
SYMBOLS = (
    "CMCSA", "KDP", "APAC", "WHF", "CFFN", "AGNC", "ANGO", "AOUT", "ASLE",
    "JVA", "AXIN", "WEN", "AACI", "HLMN", "ARCC", "GNTX", "XERS",
)
HISTORY_START = datetime(2025, 6, 1, tzinfo=UTC)
HISTORY_END = datetime(2026, 12, 17, tzinfo=UTC)
WINDOW_START = "2026-09-23"
WINDOW_END = "2026-12-16"
STARTING_CASH = 134.0
FEE_RATE = 0.0045


class MarkedStrategy:
    """Let the real strategy see the day's high as the peak and the low as a stop."""

    def __init__(self, inner: TechnicalStrategy) -> None:
        self.inner = inner
        self.config = inner.config
        self.peaks: dict[str, float] = {}

    def decide(self, symbol: str, bars: list[Bar], position: Position | None) -> TradeDecision:
        if position is None or position.qty <= 0:
            self.peaks.pop(symbol, None)
            decision = self.inner.decide(symbol, bars, None)
            if decision.action != "buy":
                return decision
            if not bars or bars[-1].timestamp < WINDOW_START:
                return TradeDecision(symbol, "hold", decision.score, decision.latest_price, ["before_window"])
            if not 5 <= decision.latest_price <= 20:
                return TradeDecision(symbol, "hold", decision.score, decision.latest_price, ["price_band"])
            return decision
        bar = bars[-1]
        prior = self.peaks.get(symbol, position.avg_entry_price)
        low = replace(position, market_value=position.qty * bar.low, high_water_price=prior)
        stopped = self.inner.protective_exit(symbol, bars, low)
        if stopped is not None and stopped.action == "sell" and any("stop" in reason for reason in stopped.reasons):
            self.peaks[symbol] = max(prior, bar.high)
            return stopped
        peak = max(prior, bar.high)
        self.peaks[symbol] = peak
        marked = replace(position, market_value=position.qty * bar.close, high_water_price=peak)
        return self.inner.decide(symbol, bars, marked)


def strategy(enabled: bool) -> MarkedStrategy:
    mapped = apply_settings_to_app_config(
        AppConfig(), TradingSettings(winners_run_enabled=enabled),
    ).strategy
    return MarkedStrategy(TechnicalStrategy(mapped))


def risk() -> RiskManager:
    return RiskManager(RiskConfig(
        max_position_pct=0.35,
        min_cash_buffer_pct=0.10,
        min_order_notional=0,
        max_order_notional=None,
        risk_per_trade_pct=0.01,
        order_qty=None,
        max_position_qty=5,
        allow_additional_buy=False,
        integer_quantity_enabled=True,
        estimated_roundtrip_cost_pct=FEE_RATE * 2,
        max_total_exposure_pct=0.70,
    ))


def allow_entry(histories, positions, account, timestamp):
    del account
    if len(positions) >= 2:
        return ()
    return tuple(
        symbol for symbol, items in histories.items()
        if items and items[-1].timestamp == timestamp
    )


def download(symbol: str) -> list[Bar]:
    start = int(HISTORY_START.timestamp())
    end = int(HISTORY_END.timestamp())
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{symbol}?period1={start}&period2={end}&interval=1d&events=div,splits&includeAdjustedClose=true"
    )
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    context = ssl.create_default_context(cafile=certifi.where())
    with urlopen(request, timeout=30, context=context) as response:
        payload = json.load(response)
    result = payload["chart"]["result"][0]
    stamps = result["timestamp"]
    quote = result["indicators"]["quote"][0]
    adjusted = result["indicators"].get("adjclose", [{}])[0].get("adjclose")
    bars: list[Bar] = []
    for index, stamp in enumerate(stamps):
        raw = [quote[name][index] for name in ("open", "high", "low", "close")]
        if any(value is None or value <= 0 for value in raw):
            continue
        close = quote["close"][index]
        factor = 1.0
        if adjusted and adjusted[index] and close:
            factor = adjusted[index] / close
        opened, high, low, closed = (value * factor for value in raw)
        # Adjustment can push a high/low off the open/close. Repair the bounds.
        high = max(high, opened, closed)
        low = min(low, opened, closed)
        if low <= 0:
            continue
        day = datetime.fromtimestamp(stamp, UTC).date().isoformat()
        bars.append(Bar(symbol, day, opened, high, low, closed, quote["volume"][index] or 0))
    return bars


def drawdown(points, start_equity: float) -> tuple[float, float]:
    peak = start_equity
    worst = 0.0
    for point in points:
        peak = max(peak, point.equity)
        worst = min(worst, point.equity - peak)
    percent = (worst / peak * 100) if peak else 0.0
    return worst, percent


def summarize(label: str, result) -> dict:
    sells = [trade for trade in result.trades if trade.side == "sell" and WINDOW_START <= trade.timestamp <= WINDOW_END]
    wins = [trade for trade in sells if trade.pnl > 0]
    losses = [trade for trade in sells if trade.pnl < 0]
    net = sum(trade.pnl for trade in sells)
    fees = sum(trade.fee + trade.allocated_entry_fee for trade in sells)
    gross = sum(trade.gross_pnl for trade in sells)
    curve = [point for point in result.equity_curve if point.timestamp >= WINDOW_START]
    start_equity = curve[0].equity if curve else STARTING_CASH
    dd_usd, dd_pct = drawdown(curve, start_equity)
    reasons: dict[str, int] = {}
    for trade in sells:
        key = trade.reasons[0] if trade.reasons else "unknown"
        reasons[key] = reasons.get(key, 0) + 1
    return {
        "label": label,
        "trades": len(sells),
        "wins": len(wins),
        "losses": len(losses),
        "scratches": len(sells) - len(wins) - len(losses),
        "win_rate_pct": (len(wins) / len(sells) * 100) if sells else None,
        "avg_win_usd": (sum(trade.pnl for trade in wins) / len(wins)) if wins else None,
        "avg_loss_usd": (sum(trade.pnl for trade in losses) / len(losses)) if losses else None,
        "expectancy_usd": (net / len(sells)) if sells else None,
        "net_pnl_usd": net,
        "gross_pnl_usd": gross,
        "fees_usd": fees,
        "max_drawdown_usd": dd_usd,
        "max_drawdown_pct": dd_pct,
        "ending_equity_usd": result.ending_value,
        "open_positions": len(result.ending_positions),
        "reasons": reasons,
    }


def main() -> None:
    bars: dict[str, list[Bar]] = {}
    missing: list[str] = []
    for symbol in SYMBOLS:
        try:
            history = download(symbol)
        except Exception as exc:  # noqa: BLE001 - report the symbol and continue
            missing.append(f"{symbol}: {exc}")
            continue
        if len(history) < 80:
            missing.append(f"{symbol}: only {len(history)} bars")
            continue
        bars[symbol] = history
    costs = BacktestCosts(commission_pct=FEE_RATE)
    rows = []
    for label, enabled in (("before", False), ("after", True)):
        result = Backtester(
            strategy(enabled), risk(), costs=costs,
            max_total_position_pct=0.70, max_buys_per_cycle=1, entry_selector=allow_entry,
        ).run(bars, STARTING_CASH)
        rows.append(summarize(label, result))
    print(json.dumps({"window": [WINDOW_START, WINDOW_END], "symbols": sorted(bars),
                      "missing": missing, "fee_rate_per_side": FEE_RATE,
                      "starting_cash": STARTING_CASH, "runs": rows}, indent=2))


if __name__ == "__main__":
    main()
