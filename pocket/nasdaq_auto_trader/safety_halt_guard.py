"""Automatic entry-blocking safety halt guard for small-account ETF live trading.

Design rules (no per-order human approval; engine enforces automatically):
- Blocking halt (B): blocks NEW BUY entries and cancels app-submitted open
  (unfilled) BUY orders, plus emits alerts/audit logs.
- NEVER liquidates holdings, NEVER cancels protective sells, NEVER blocks
  protective stop-loss sells (including -25% disaster stop), and NEVER turns
  off live mode or revokes recurring consent.
- Persists state to disk (safety-halt-guard.json) so halts survive restarts.
  Fail-closed: if the state file exists but is unreadable/corrupt, new buys
  are blocked until repaired.
- Multiple concurrent halt reasons require every active reason to clear before
  new buys resume.
- All trading dates use US Eastern time (America/New_York).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Callable
import json
import os

from .market_hours import EASTERN, regular_market_session

UTC = timezone.utc


@dataclass(frozen=True, slots=True)
class SafetyHaltConfig:
    daily_loss_limit_pct: float = 0.02          # -2.0% of prior-session close equity
    consecutive_loss_limit: int = 3             # 3 consecutive net-losing closed trades
    max_quote_age_seconds: float = 60.0         # keep existing 60s quote freshness
    max_quote_future_seconds: float = 5.0       # reject quote timestamps >5s in future
    data_recovery_successes: int = 2            # 2 consecutive clean fetches to resume
    max_fill_deviation_pct: float = 0.005       # >0.5% adverse vs original planned price
    max_buy_spread_pct: float = 0.002           # >0.20% bid-ask spread skips buy order
    api_error_halt_threshold: int = 3           # 3 consecutive query errors -> halt
    api_recovery_successes: int = 2             # 2 consecutive successful queries -> resume
    max_daily_buy_attempts: int = 2             # 2 buy attempts/day (protective sells excluded)
    consent_warn_hours: tuple[float, ...] = (48.0, 24.0)

    def __post_init__(self) -> None:
        if not isfinite(self.daily_loss_limit_pct) or self.daily_loss_limit_pct <= 0:
            raise ValueError("daily_loss_limit_pct must be > 0")
        if self.consecutive_loss_limit < 1:
            raise ValueError("consecutive_loss_limit must be >= 1")
        if not isfinite(self.max_quote_age_seconds) or self.max_quote_age_seconds <= 0:
            raise ValueError("max_quote_age_seconds must be > 0")
        if not isfinite(self.max_fill_deviation_pct) or self.max_fill_deviation_pct <= 0:
            raise ValueError("max_fill_deviation_pct must be > 0")
        if not isfinite(self.max_buy_spread_pct) or self.max_buy_spread_pct <= 0:
            raise ValueError("max_buy_spread_pct must be > 0")
        if self.max_daily_buy_attempts < 1:
            raise ValueError("max_daily_buy_attempts must be >= 1")


def safety_halt_guard_path(session_path: Path | None) -> Path | None:
    if session_path is None:
        return None
    return session_path.with_name("safety-halt-guard.json")


def _eastern_date(now: datetime) -> str:
    return now.astimezone(EASTERN).date().isoformat()


def previous_us_trading_day(today: date, holidays: set[date] | None = None) -> date:
    """Return the most recent completed US trading weekday strictly before today."""
    try:
        import pandas_market_calendars as mcal  # type: ignore

        cal = mcal.get_calendar("NASDAQ")
        start = today - timedelta(days=14)
        sched = cal.schedule(start_date=start.isoformat(), end_date=(today - timedelta(days=1)).isoformat())
        if len(sched.index) > 0:
            return sched.index[-1].date()
    except Exception:  # noqa: BLE001 - fall back to weekday calendar
        pass
    hols = holidays or set()
    d = today - timedelta(days=1)
    while d.weekday() >= 5 or d in hols:
        d -= timedelta(days=1)
    return d


def check_quote_freshness(
    quote_timestamp: datetime | None,
    now: datetime,
    config: SafetyHaltConfig | None = None,
) -> str:
    """Return '' when quote timestamp is valid/fresh, else a block reason."""
    cfg = config or SafetyHaltConfig()
    if quote_timestamp is None:
        return "market_data_quote_missing"
    q_ts = quote_timestamp if quote_timestamp.tzinfo else quote_timestamp.replace(tzinfo=UTC)
    now_ts = now if now.tzinfo else now.replace(tzinfo=UTC)
    delta = (now_ts - q_ts).total_seconds()
    if delta < -cfg.max_quote_future_seconds:
        return "market_data_quote_future_timestamp"
    if delta > cfg.max_quote_age_seconds:
        return "market_data_quote_stale"
    return ""


def check_daily_bars_freshness(
    latest_bar_date: date | datetime | str | None,
    now: datetime,
    *,
    require_during_closed_market: bool = False,
    holidays: set[date] | None = None,
) -> str:
    """Require the last completed US trading day's daily bar during regular session."""
    if not require_during_closed_market and not regular_market_session(now).is_open:
        return ""
    if latest_bar_date is None:
        return "market_data_daily_bar_missing"
    if isinstance(latest_bar_date, datetime):
        bar_day = latest_bar_date.astimezone(EASTERN).date()
    elif isinstance(latest_bar_date, date):
        bar_day = latest_bar_date
    else:
        bar_day = date.fromisoformat(str(latest_bar_date)[:10])
    today_et = now.astimezone(EASTERN).date()
    expected = previous_us_trading_day(today_et, holidays=holidays)
    if bar_day < expected:
        return "market_data_daily_bar_stale"
    return ""


def check_pre_submit_buy_price(
    planned_price: float,
    bid: float,
    ask: float,
    config: SafetyHaltConfig | None = None,
) -> str:
    """Check pre-submit buy spread (>0.20%) and adverse deviation vs original planned price (>0.5%)."""
    cfg = config or SafetyHaltConfig()
    if not (isfinite(planned_price) and planned_price > 0 and isfinite(bid) and bid > 0 and isfinite(ask) and ask > 0):
        return "pre_submit_quote_invalid"
    if ask < bid:
        return "pre_submit_quote_crossed"
    midpoint = (bid + ask) / 2.0
    spread_pct = (ask - bid) / midpoint
    if spread_pct > cfg.max_buy_spread_pct + 1e-12:
        return "buy_spread_too_wide"
    adverse_pct = (ask - planned_price) / planned_price
    if adverse_pct > cfg.max_fill_deviation_pct + 1e-12:
        return "pre_submit_price_deviation"
    return ""


def check_post_fill_deviation(
    side: str,
    planned_price: float,
    fill_price: float,
    limit_price: float | None = None,
    config: SafetyHaltConfig | None = None,
) -> str:
    """Check adverse fill deviation vs original planned price (>0.5%) or limit violation."""
    cfg = config or SafetyHaltConfig()
    if not (isfinite(planned_price) and planned_price > 0 and isfinite(fill_price) and fill_price > 0):
        return ""
    is_buy = side.lower() == "buy"
    if is_buy:
        if limit_price is not None and isfinite(limit_price) and fill_price > limit_price + 1e-9:
            return "fill_limit_price_violated"
        adverse = (fill_price - planned_price) / planned_price
    else:
        adverse = (planned_price - fill_price) / planned_price
    if adverse > cfg.max_fill_deviation_pct + 1e-12:
        return "fill_price_deviation_exceeded"
    return ""


def consent_expiry_alerts(
    expires_at: str | datetime | None,
    now: datetime,
    config: SafetyHaltConfig | None = None,
) -> list[dict[str, Any]]:
    """Return 48h/24h/expired alerts for recurring live consent."""
    cfg = config or SafetyHaltConfig()
    if not expires_at:
        return []
    try:
        exp = expires_at if isinstance(expires_at, datetime) else datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return []
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=UTC)
    now_ts = now if now.tzinfo else now.replace(tzinfo=UTC)
    remaining_hours = (exp - now_ts).total_seconds() / 3600.0
    if remaining_hours <= 0:
        return [{
            "code": "consent_expired",
            "level": "warning",
            "message": "30일 자동운용 동의가 만료되어 신규 주문이 중단되었습니다. 읽기 전용 감시만 유지됩니다.",
        }]
    thresholds = sorted(cfg.consent_warn_hours)  # e.g. [24.0, 48.0]
    for hours in thresholds:
        if remaining_hours <= hours:
            h_int = int(round(hours))
            return [{
                "code": f"consent_expiring_{h_int}h",
                "level": "warning",
                "message": f"30일 자동운용 동의가 {remaining_hours:.1f}시간 후 만료됩니다({h_int}시간 전 알림). 만료 전에 갱신해 주세요.",
            }]
    return []


def cancel_open_buy_orders(broker: Any, symbol: str | None = None) -> dict[str, Any]:
    """Cancel ONLY open unfilled BUY orders on the broker; never cancel protective sells."""
    result: dict[str, Any] = {"attempted": 0, "cancelled": [], "failed": [], "skipped_sells": 0}
    list_open = getattr(broker, "list_open_orders", None)
    cancel_fn = getattr(broker, "cancel_order", None)
    if not callable(list_open) or not callable(cancel_fn):
        return result
    try:
        open_orders = list(list_open())
    except Exception as exc:  # noqa: BLE001
        result["failed"].append({"error": type(exc).__name__})
        return result
    for item in open_orders:
        side = str(getattr(item, "side", "")).lower()
        sym = str(getattr(item, "symbol", "")).upper()
        if side != "buy":
            result["skipped_sells"] += 1
            continue
        if symbol and sym != symbol.upper():
            continue
        result["attempted"] += 1
        try:
            cancel_fn(item)
            result["cancelled"].append({"symbol": sym, "order_id": str(getattr(item, "order_id", ""))})
        except Exception as exc:  # noqa: BLE001
            result["failed"].append({"symbol": sym, "error": type(exc).__name__})
    return result


class SafetyHaltGuard:
    """Persistent automatic safety-halt state machine (blocks NEW BUYS only)."""

    def __init__(
        self,
        path: Path | None,
        config: SafetyHaltConfig | None = None,
        *,
        audit_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.path = path
        self.config = config or SafetyHaltConfig()
        self._audit = audit_callback
        self._corrupt = False

    def _default_state(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "daily_halts": {},              # market_date -> {reason: {at, detail}}
            "session_baselines": {},        # market_date -> {equity, source, at}
            "consecutive_losses": 0,
            "processed_trade_ids": [],      # dedupe partial fills / replays
            "consecutive_loss_halt_day": "",
            "daily_buy_attempts": {},       # market_date -> int
            "api_consecutive_errors": 0,
            "api_recovery_ok": 0,
            "api_halt_reason": "",          # "" | "api_consecutive_errors" | "api_auth_error"
            "symbol_data_halts": {},        # symbol -> {reason, recovery_ok, at}
        }

    def _load(self) -> dict[str, Any]:
        self._corrupt = False
        if self.path is None or not self.path.exists():
            return self._default_state()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not a dict")
            base = self._default_state()
            base.update(raw)
            return base
        except (OSError, ValueError):
            self._corrupt = True
            return self._default_state()

    def _save(self, state: dict[str, Any]) -> None:
        if self.path is None or self._corrupt:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def _emit_audit(self, event_type: str, payload: dict[str, Any]) -> None:
        if callable(self._audit):
            try:
                self._audit(event_type, payload)
            except Exception:  # noqa: BLE001 - alert/audit failure must never prevent blocking
                pass

    def _add_daily_halt(self, state: dict[str, Any], day: str, reason: str, detail: dict[str, Any], now: datetime) -> bool:
        day_map = state["daily_halts"].setdefault(day, {})
        is_new = reason not in day_map
        if is_new:
            day_map[reason] = {"at": now.isoformat(), **detail}
            self._emit_audit("safety_halt_triggered", {"market_date": day, "reason": reason, **detail})
        return is_new

    def _rollover_if_new_day(self, state: dict[str, Any], day: str) -> None:
        # Auto-reset consecutive-loss halt on the next regular session day so
        # the engine never deadlocks waiting for a winning trade while buys are blocked.
        halt_day = state.get("consecutive_loss_halt_day") or ""
        if halt_day and day > halt_day:
            state["consecutive_losses"] = 0
            state["consecutive_loss_halt_day"] = ""
            self._emit_audit("safety_halt_auto_reset", {"market_date": day, "reason": "consecutive_losses_new_session"})

    # --- 1. Daily loss (-2% including unrealized + realized + fees, cashflow-adjusted) ---
    def set_session_baseline(self, equity: float, now: datetime, source: str = "prior_session_close") -> None:
        if not isfinite(equity) or equity <= 0:
            return
        state = self._load()
        if self._corrupt:
            return
        day = _eastern_date(now)
        if day not in state["session_baselines"]:
            state["session_baselines"][day] = {"equity": float(equity), "source": source, "at": now.isoformat()}
            self._save(state)

    def evaluate_daily_loss(
        self,
        current_equity: float,
        now: datetime,
        *,
        baseline_equity: float | None = None,
        external_net_flows: float = 0.0,
        broker: Any = None,
    ) -> str:
        """Evaluate daily loss vs session baseline. Returns halt reason or ''."""
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        day = _eastern_date(now)
        self._rollover_if_new_day(state, day)
        stored = state["session_baselines"].get(day)
        if stored is not None:
            base = float(stored["equity"])
        elif baseline_equity is not None and isfinite(baseline_equity) and baseline_equity > 0:
            base = float(baseline_equity)
            state["session_baselines"][day] = {"equity": base, "source": "provided", "at": now.isoformat()}
        else:
            self._save(state)
            return "daily_loss_baseline_missing"

        if not isfinite(current_equity) or current_equity <= 0:
            self._save(state)
            return "daily_loss_equity_invalid"

        adjusted_equity = current_equity - (external_net_flows if isfinite(external_net_flows) else 0.0)
        allowed_loss = base * self.config.daily_loss_limit_pct
        loss_usd = base - adjusted_equity
        if loss_usd >= allowed_loss - 1e-9:
            newly = self._add_daily_halt(
                state,
                day,
                "daily_loss_limit",
                {
                    "baseline_equity": round(base, 4),
                    "adjusted_equity": round(adjusted_equity, 4),
                    "loss_usd": round(loss_usd, 4),
                    "limit_usd": round(allowed_loss, 4),
                },
                now,
            )
            self._save(state)
            if newly and broker is not None:
                cancel_open_buy_orders(broker)
            return "daily_loss_limit"
        self._save(state)
        return "daily_loss_limit" if "daily_loss_limit" in state["daily_halts"].get(day, {}) else ""

    # --- 2. 3 consecutive losing closed trades (net of fees; auto-resets next session) ---
    def record_closed_trade(
        self,
        trade_id: str,
        net_pnl_usd: float,
        now: datetime,
        *,
        broker: Any = None,
    ) -> str:
        """Record a completed closed trade (net of fees). Deduplicates partial fills by trade_id."""
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        day = _eastern_date(now)
        self._rollover_if_new_day(state, day)
        if trade_id and trade_id in state["processed_trade_ids"]:
            return "consecutive_loss_limit" if "consecutive_loss_limit" in state["daily_halts"].get(day, {}) else ""
        if trade_id:
            state["processed_trade_ids"] = (state["processed_trade_ids"] + [trade_id])[-200:]
        if net_pnl_usd < -1e-9:
            state["consecutive_losses"] = int(state.get("consecutive_losses", 0)) + 1
        elif net_pnl_usd > 1e-9:
            state["consecutive_losses"] = 0
        # exact 0 leaves counter unchanged
        reason = ""
        if state["consecutive_losses"] >= self.config.consecutive_loss_limit:
            state["consecutive_loss_halt_day"] = day
            newly = self._add_daily_halt(
                state,
                day,
                "consecutive_loss_limit",
                {"consecutive_losses": state["consecutive_losses"]},
                now,
            )
            if newly and broker is not None:
                cancel_open_buy_orders(broker)
            reason = "consecutive_loss_limit"
        self._save(state)
        return reason

    # --- 3. Data staleness (quote >60s / future >5s / daily bar missing) ---
    def record_data_status(
        self,
        symbol: str,
        stale_reason: str,
        now: datetime,
        *,
        broker: Any = None,
    ) -> str:
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        sym = symbol.upper()
        halts = state["symbol_data_halts"]
        if stale_reason:
            was_halted = sym in halts
            halts[sym] = {"reason": stale_reason, "recovery_ok": 0, "at": now.isoformat()}
            self._save(state)
            if not was_halted:
                self._emit_audit("safety_halt_data_stale", {"symbol": sym, "reason": stale_reason})
                if broker is not None:
                    cancel_open_buy_orders(broker, symbol=sym)
            return stale_reason
        if sym in halts:
            halts[sym]["recovery_ok"] = int(halts[sym].get("recovery_ok", 0)) + 1
            if halts[sym]["recovery_ok"] >= self.config.data_recovery_successes:
                del halts[sym]
                self._emit_audit("safety_halt_data_recovered", {"symbol": sym})
            self._save(state)
            return halts[sym]["reason"] if sym in halts else ""
        return ""

    # --- 4. Post-fill deviation (>0.5% adverse vs original planned price, or limit violated) ---
    def record_fill_deviation(
        self,
        symbol: str,
        side: str,
        planned_price: float,
        fill_price: float,
        now: datetime,
        *,
        limit_price: float | None = None,
        broker: Any = None,
    ) -> str:
        reason = check_post_fill_deviation(side, planned_price, fill_price, limit_price=limit_price, config=self.config)
        if not reason:
            return ""
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        day = _eastern_date(now)
        newly = self._add_daily_halt(
            state,
            day,
            reason,
            {"symbol": symbol.upper(), "side": side, "planned_price": planned_price, "fill_price": fill_price},
            now,
        )
        self._save(state)
        if newly and broker is not None:
            cancel_open_buy_orders(broker)
        return reason

    # --- 6. API errors (1 -> skip cycle, 3 consecutive or 1 auth -> halt; 2 clean -> recover) ---
    def record_api_error(self, now: datetime, *, auth_error: bool = False, broker: Any = None) -> str:
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        state["api_recovery_ok"] = 0
        if auth_error:
            was = state.get("api_halt_reason") == "api_auth_error"
            state["api_halt_reason"] = "api_auth_error"
            self._save(state)
            if not was:
                self._emit_audit("safety_halt_triggered", {"reason": "api_auth_error"})
                if broker is not None:
                    cancel_open_buy_orders(broker)
            return "api_auth_error"
        state["api_consecutive_errors"] = int(state.get("api_consecutive_errors", 0)) + 1
        if state["api_consecutive_errors"] >= self.config.api_error_halt_threshold:
            was = bool(state.get("api_halt_reason"))
            state["api_halt_reason"] = "api_consecutive_errors"
            self._save(state)
            if not was:
                self._emit_audit("safety_halt_triggered", {"reason": "api_consecutive_errors", "count": state["api_consecutive_errors"]})
                if broker is not None:
                    cancel_open_buy_orders(broker)
            return "api_consecutive_errors"
        self._save(state)
        return "api_query_error_skip_cycle"

    def record_api_success(self, now: datetime, *, auth_recovered: bool = False) -> None:
        state = self._load()
        if self._corrupt:
            return
        state["api_consecutive_errors"] = 0
        halt = state.get("api_halt_reason") or ""
        if halt == "api_auth_error":
            if auth_recovered:
                state["api_halt_reason"] = ""
                state["api_recovery_ok"] = 0
                self._emit_audit("safety_halt_api_recovered", {"reason": "api_auth_error"})
        elif halt == "api_consecutive_errors":
            state["api_recovery_ok"] = int(state.get("api_recovery_ok", 0)) + 1
            if state["api_recovery_ok"] >= self.config.api_recovery_successes:
                state["api_halt_reason"] = ""
                state["api_recovery_ok"] = 0
                self._emit_audit("safety_halt_api_recovered", {"reason": "api_consecutive_errors"})
        self._save(state)

    # --- 7. Daily buy attempt counter (max 2/day; protective sells excluded) ---
    def record_buy_attempt(self, now: datetime) -> int:
        state = self._load()
        if self._corrupt:
            return self.config.max_daily_buy_attempts
        day = _eastern_date(now)
        count = int(state["daily_buy_attempts"].get(day, 0)) + 1
        state["daily_buy_attempts"][day] = count
        self._save(state)
        return count

    # --- Unified order check: NEVER blocks protective sells ---
    def order_block_reason(self, side: str, symbol: str, now: datetime) -> str:
        """Return block reason for an order. Protective sells ALWAYS return ''."""
        if str(side).lower() != "buy":
            return ""
        state = self._load()
        if self._corrupt:
            return "safety_halt_state_unreadable"
        day = _eastern_date(now)
        self._rollover_if_new_day(state, day)
        self._save(state)
        reasons = self.active_buy_halts(now, symbol=symbol)
        if reasons:
            return reasons[0]
        if int(state["daily_buy_attempts"].get(day, 0)) >= self.config.max_daily_buy_attempts:
            return "daily_buy_attempt_limit"
        return ""

    def active_buy_halts(self, now: datetime, *, symbol: str | None = None) -> list[str]:
        state = self._load()
        if self._corrupt:
            return ["safety_halt_state_unreadable"]
        day = _eastern_date(now)
        self._rollover_if_new_day(state, day)
        reasons: list[str] = []
        day_halts = state["daily_halts"].get(day, {})
        for r in sorted(day_halts.keys()):
            reasons.append(r)
        if state.get("api_halt_reason"):
            reasons.append(state["api_halt_reason"])
        sym_halts = state.get("symbol_data_halts") or {}
        if symbol is not None:
            entry = sym_halts.get(symbol.upper())
            if entry:
                reasons.append(entry["reason"])
        else:
            for sym, entry in sorted(sym_halts.items()):
                reasons.append(f"{entry['reason']}:{sym}")
        return reasons

    def summary(self, now: datetime) -> dict[str, Any]:
        state = self._load()
        day = _eastern_date(now)
        if self._corrupt:
            return {
                "market_date": day,
                "halted": True,
                "reasons": ["safety_halt_state_unreadable"],
                "daily_buy_attempts": 0,
                "max_daily_buy_attempts": self.config.max_daily_buy_attempts,
                "consecutive_losses": 0,
            }
        self._rollover_if_new_day(state, day)
        reasons = self.active_buy_halts(now)
        attempts = int(state["daily_buy_attempts"].get(day, 0))
        if attempts >= self.config.max_daily_buy_attempts and "daily_buy_attempt_limit" not in reasons:
            reasons.append("daily_buy_attempt_limit")
        return {
            "market_date": day,
            "halted": bool(reasons),
            "reasons": reasons,
            "daily_buy_attempts": attempts,
            "max_daily_buy_attempts": self.config.max_daily_buy_attempts,
            "consecutive_losses": int(state.get("consecutive_losses", 0)),
        }
