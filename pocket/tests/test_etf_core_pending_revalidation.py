from dataclasses import dataclass
from pathlib import Path

from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.ai_quant_lab.audit_logger import NullAuditLogger
from nasdaq_auto_trader.automatic_order_audit import AutomaticOrderAuditor
from nasdaq_auto_trader.automatic_order_guard import AutomaticOrderGuard
from nasdaq_auto_trader.automatic_order_pending import (
    PendingOrderCheck,
    automatic_pending_order_block,
)
from nasdaq_auto_trader.automatic_order_types import (
    AutomaticOrderBlock,
    AutomaticOrderContext,
    AutomaticOrderPermit,
)
from nasdaq_auto_trader.automatic_risk import AutomaticRiskLimits, CycleReservationLedger
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_manager import TradingSessionState, TradingSettings
from nasdaq_auto_trader.engine import TradingEngine
from nasdaq_auto_trader.etf_core_mode import core_risk_limits
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position, TradeDecision
from nasdaq_auto_trader.risk import RiskConfig
from nasdaq_auto_trader.session_claims import SignalKey
from nasdaq_auto_trader.strategy_config import StrategyConfig
from nasdaq_auto_trader.trading_session_store import TradingSessionStore

# 2026-12-23 US regular-session replay. Synthetic figures only.
EQUITY = 133.76
SETTLED_CASH = 89.25
SPYM_PRICE = 85.73
FEE_RATE = 0.0045
ACCOUNT = AccountSnapshot(SETTLED_CASH, EQUITY, SETTLED_CASH)
SPYM_ORDER = OrderRequest("SPYM", "buy", type="limit", qty=1.0, limit_price=SPYM_PRICE)
SPYM_DECISION = TradeDecision(
    "SPYM", "buy", 7, SPYM_PRICE, ["etf_core_entry"], SPYM_PRICE * 0.25,
)
LEGACY_LIMITS = AutomaticRiskLimits(
    max_single_position_pct=0.30,
    max_total_exposure_pct=None,
    max_order_notional=35.0,
    max_orders_per_day=6,
    risk_per_trade_pct=0.01,
    max_daily_loss_pct=0.02,
    cash_only_portfolio=True,
)
LEGACY_RISK = RiskConfig(
    max_position_pct=0.30,
    max_order_notional=35.0,
    risk_per_trade_pct=0.01,
    integer_quantity_enabled=True,
    cash_only_portfolio=True,
    max_total_exposure_pct=None,
    min_order_notional=1.0,
)


@dataclass(frozen=True, slots=True)
class PendingOrder:
    symbol: str
    side: str


class ReplayBroker:
    def __init__(self, account=ACCOUNT, positions=None, pending=()):
        self.account = account
        self.positions = positions or {}
        self.pending = pending

    def list_open_orders(self):
        return self.pending

    def get_account(self, refresh=False):
        del refresh
        return self.account

    def list_positions(self, refresh=False):
        del refresh
        return self.positions

    def submit_order(self, order):
        raise AssertionError(f"pending revalidation must not submit {order.symbol}")


def _engine(
    tmp_path: Path,
    *,
    account=ACCOUNT,
    positions=None,
    pending=(),
    etf_core=True,
    starting_equity=EQUITY,
    allow_additional_buy=False,
):
    paths = StrategyArtifactPaths.from_root(tmp_path / "artifacts")
    guard = AutomaticOrderGuard(
        paths, TradingSessionStore(tmp_path / "session.json"), NullAuditLogger(),
    )
    broker = ReplayBroker(account=account, positions=positions, pending=pending)
    settings = TradingSettings(
        integer_quantity_enabled=True,
        etf_core_mode_enabled=etf_core,
        require_confirm_before_buy=False,
        require_confirm_before_sell=False,
        dry_run=True,
        allow_additional_buy=allow_additional_buy,
        max_daily_loss_rate=5.0,
    )
    engine = TradingEngine(
        AppConfig(
            mode="dry_run",
            strategy=StrategyConfig(etf_core_mode_enabled=etf_core),
            risk=LEGACY_RISK,
        ),
        broker=broker,
        market_data=broker,
        trading_settings=settings,
        trading_session_state=TradingSessionState(starting_equity=starting_equity),
        strategy_artifact_paths=paths,
        automatic_order_guard=guard,
    )
    engine.automatic_risk_limits = LEGACY_LIMITS
    return engine


def test_settled_cash_covers_one_spym_share_plus_fee():
    assert SPYM_PRICE * (1 + FEE_RATE) <= SETTLED_CASH
    assert SPYM_PRICE > LEGACY_LIMITS.max_order_notional
    assert SPYM_PRICE > EQUITY * LEGACY_LIMITS.max_single_position_pct


def test_legacy_build_order_still_rejects_one_spym_share(tmp_path: Path):
    engine = _engine(tmp_path)
    assert engine.risk_manager.build_order(SPYM_DECISION, ACCOUNT, None, SPYM_PRICE) is None


def test_legacy_apply_limits_still_reject_one_spym_share():
    _, reason = CycleReservationLedger().apply_limits(
        SPYM_ORDER, SPYM_DECISION, SPYM_PRICE, ACCOUNT, {}, LEGACY_LIMITS, 0, EQUITY,
        integer_quantity_enabled=True,
    )
    assert reason != ""


def test_core_apply_limits_accept_one_spym_share_on_2026_12_23_account():
    capped, reason = CycleReservationLedger().apply_limits(
        SPYM_ORDER, SPYM_DECISION, SPYM_PRICE, ACCOUNT, {},
        core_risk_limits(LEGACY_LIMITS), 0, EQUITY,
        integer_quantity_enabled=True,
    )
    assert reason == ""
    assert capped.qty == 1.0


def test_pending_revalidation_accepts_one_spym_share_when_core_mode_on(tmp_path: Path):
    engine = _engine(tmp_path)
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, PendingOrderCheck)
    assert result.initial_position_qty == 0.0


def test_pending_revalidation_blocks_core_buy_when_settled_cash_cannot_cover_fee(tmp_path: Path):
    # Raw notional still fits, but price * (1 + fee) exceeds spendable cash.
    cash = 86.00
    assert SPYM_PRICE <= cash < SPYM_PRICE * (1 + FEE_RATE)
    engine = _engine(tmp_path, account=AccountSnapshot(cash, EQUITY, cash))
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "automatic_order_capacity_changed"


def test_pending_revalidation_blocks_core_buy_when_spym_already_held(tmp_path: Path):
    held = {"SPYM": Position("SPYM", 1.0, SPYM_PRICE, SPYM_PRICE)}
    engine = _engine(tmp_path, positions=held, allow_additional_buy=True)
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "automatic_order_capacity_changed"


def test_pending_revalidation_blocks_core_buy_when_open_order_exists(tmp_path: Path):
    engine = _engine(tmp_path, pending=(PendingOrder("SPYM", "buy"),))
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "automatic_symbol_open_order_pending"


def test_pending_revalidation_blocks_core_buy_when_daily_loss_limit_reached(tmp_path: Path):
    engine = _engine(tmp_path, starting_equity=140.0)
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "learned_daily_loss_limit_reached"


def test_core_apply_limits_still_enforce_daily_loss():
    _, reason = CycleReservationLedger().apply_limits(
        SPYM_ORDER, SPYM_DECISION, SPYM_PRICE, ACCOUNT, {},
        core_risk_limits(LEGACY_LIMITS), 0, 140.0,
        integer_quantity_enabled=True,
    )
    assert reason == "learned_daily_loss_limit_reached"


def test_pending_revalidation_keeps_legacy_limits_for_non_core_stock(tmp_path: Path):
    engine = _engine(tmp_path)
    order = OrderRequest("AAPL", "buy", type="limit", qty=1.0, limit_price=50.0)
    result = automatic_pending_order_block(engine, order, 50.0, risk_per_share=1.5)
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "automatic_order_capacity_changed"


def test_pending_revalidation_keeps_legacy_limits_when_core_mode_off(tmp_path: Path):
    engine = _engine(tmp_path, etf_core=False)
    result = automatic_pending_order_block(
        engine, SPYM_ORDER, SPYM_PRICE, risk_per_share=SPYM_DECISION.risk_per_share,
    )
    assert isinstance(result, AutomaticOrderBlock)
    assert result.reason == "automatic_order_capacity_changed"


def test_non_core_apply_limits_still_enforce_legacy_caps():
    order = OrderRequest("AAPL", "buy", type="limit", qty=1.0, limit_price=50.0)
    decision = TradeDecision("AAPL", "buy", 7, 50.0, ["sma_trend"], 1.5)
    _, reason = CycleReservationLedger().apply_limits(
        order, decision, 50.0, ACCOUNT, {}, LEGACY_LIMITS, 0, EQUITY,
        integer_quantity_enabled=True,
    )
    assert reason != ""


def test_finish_preserves_pre_submit_block_reason(tmp_path: Path):
    store = TradingSessionStore(tmp_path / "session.json")
    key = SignalKey("2026-12-23", "test", "v1", "SPYM", "buy", "core-entry")
    assert store.claim(key).granted
    audit = NullAuditLogger()
    context = AutomaticOrderContext(
        "test", "v1", "test", "test", "2026-12-23", "test", "live", "core-entry",
        0, 0, 0, False, False, True,
    )
    AutomaticOrderAuditor(audit, store).finish(
        AutomaticOrderPermit(key, context, 0.0),
        {"status": "blocked", "reason": "automatic_order_capacity_changed"},
    )
    blocked = [event for event in audit.events if event.event_type == "automatic_order_blocked"]
    assert len(blocked) == 1
    assert blocked[0].payload["reason"] == "automatic_order_capacity_changed"
    assert blocked[0].payload["broker_submitted"] is False


def test_finish_keeps_generic_reason_when_broker_response_has_none(tmp_path: Path):
    store = TradingSessionStore(tmp_path / "session.json")
    key = SignalKey("2026-12-23", "test", "v1", "SPYM", "buy", "rejected")
    assert store.claim(key).granted
    audit = NullAuditLogger()
    context = AutomaticOrderContext(
        "test", "v1", "test", "test", "2026-12-23", "test", "live", "rejected",
        0, 0, 0, False, False, True,
    )
    AutomaticOrderAuditor(audit, store).finish(
        AutomaticOrderPermit(key, context, 0.0),
        {"status": "rejected"},
    )
    blocked = [event for event in audit.events if event.event_type == "automatic_order_blocked"]
    assert blocked[0].payload["reason"] == "broker_response_not_submitted"
