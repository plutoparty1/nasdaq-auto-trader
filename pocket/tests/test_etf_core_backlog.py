import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.automatic_risk import AutomaticRiskLimits, CycleReservationLedger
from nasdaq_auto_trader.brokers.kis_client import KISCredentials
from nasdaq_auto_trader.brokers.kis_exchange import order_exchange, price_exchange
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_manager import TradingSessionState, TradingSettings
from nasdaq_auto_trader.config_runtime import apply_settings_to_app_config
from nasdaq_auto_trader.config_storage import save_settings, load_or_create_settings, settings_from_dict
from nasdaq_auto_trader.engine import TradingEngine
from nasdaq_auto_trader.etf_core_mode import core_buy_order, core_risk_limits
from nasdaq_auto_trader.models import AccountSnapshot, Position, TradeDecision
from nasdaq_auto_trader.risk import RiskConfig
from nasdaq_auto_trader.strategy_config import StrategyConfig
from tests.config_engine_fixtures import compact_strategy_config
from tests.test_auto_symbol_engine import AUTO_TEST_NOW, _AcceptedBroker, _AutoMarketData, _guard, _write_paper_strategy

CORE = StrategyConfig(etf_core_mode_enabled=True)


class _CoreMarketData(_AutoMarketData):
    """Universe small caps at ~$239 plus a realistic SPYM series ending at $78."""

    def get_stock_bars(self, symbols, timeframe, start, end=None, limit=1000):
        bars = super().get_stock_bars(symbols, timeframe, start, end, limit)
        if "SPYM" in bars:
            bars["SPYM"] = [replace(bar, open=bar.close * 0.39 - 0.1, high=bar.close * 0.39 + 0.3,
                                    low=bar.close * 0.39 - 0.3, close=bar.close * 0.39 / 239 * 239,
                                    volume=5_000_000) for bar in bars["SPYM"]]
            last = bars["SPYM"][-1]
            scale = 78.0 / last.close
            bars["SPYM"] = [replace(bar, open=bar.open * scale, high=bar.high * scale, low=bar.low * scale,
                                    close=bar.close * scale) for bar in bars["SPYM"]]
        return bars

    def get_latest_quotes(self, symbols):
        quotes = super().get_latest_quotes(symbols)
        if "SPYM" in quotes:
            quotes["SPYM"] = {"bp": 77.99, "ap": 78.01}
        return quotes
SMALL = AccountSnapshot(135.0, 135.0, 135.0)


def _buy(symbol="SPYM", price=78.0):
    return TradeDecision(symbol, "buy", 8, price, ["etf_core_entry"], price * 0.25)


class CoreSizingTests(unittest.TestCase):
    def test_small_account_buys_one_whole_share(self):
        order = core_buy_order(CORE, _buy(), SMALL, None)
        self.assertIsNotNone(order)
        self.assertEqual(order.qty, 1.0)
        self.assertEqual(order.type, "limit")
        self.assertEqual(order.limit_price, 78.0)

    def test_cash_buffer_and_fee_are_enforced(self):
        # 2% buffer of 135 = 2.70; 132.30 / (66 * 1.0045) = 1.995 -> 1 share, not 2.
        self.assertEqual(core_buy_order(CORE, _buy(price=66.0), SMALL, None).qty, 1.0)
        # Single whole share is allowed whenever spendable cash covers price * (1 + fee).
        self.assertEqual(core_buy_order(CORE, _buy(price=133.0), SMALL, None).qty, 1.0)
        self.assertIsNone(core_buy_order(CORE, _buy(price=134.70), SMALL, None))
        self.assertIsNone(core_buy_order(CORE, _buy(price=140.0), SMALL, None))

    def test_small_account_single_share_spym_unblocked_after_settlement(self):
        # Real account replay: equity=133.70, settled cash 69.43 -> 89.18 after SLN settles.
        before_settle = AccountSnapshot(69.43, 133.70, 69.43)
        after_settle = AccountSnapshot(89.18, 133.70, 89.18)
        self.assertIsNone(core_buy_order(CORE, _buy(price=86.06), before_settle, None))
        for price in (86.06, 87.50, 88.70):
            order = core_buy_order(CORE, _buy(price=price), after_settle, None)
            self.assertIsNotNone(order, f"Expected 1 share of SPYM at USD {price}")
            self.assertEqual(order.qty, 1.0)
        # Above cash / (1 + fee) is still strictly rejected.
        self.assertIsNone(core_buy_order(CORE, _buy(price=89.00), after_settle, None))

    def test_non_core_held_or_disabled_returns_none(self):
        self.assertIsNone(core_buy_order(CORE, _buy("AAPL"), SMALL, None))
        held = Position("SPYM", 1, 78, 78)
        self.assertIsNone(core_buy_order(CORE, _buy(), SMALL, held))
        self.assertIsNone(core_buy_order(StrategyConfig(), _buy(), SMALL, None))

    def test_core_limits_keep_daily_order_and_loss_guards(self):
        limits = AutomaticRiskLimits(0.1, 0.3, 35, 2, 0.01, 0.02)
        core = core_risk_limits(limits)
        self.assertEqual(core.max_orders_per_day, 2)
        self.assertEqual(core.max_daily_loss_pct, 0.02)
        order = core_buy_order(CORE, _buy(), SMALL, None)
        ledger = CycleReservationLedger()
        _, reason = ledger.apply_limits(order, _buy(), 78.0, SMALL, {}, core, 0, 135.0,
                                        integer_quantity_enabled=True)
        self.assertEqual(reason, "")
        _, reason = ledger.apply_limits(order, _buy(), 78.0, SMALL, {}, core, 2, 135.0)
        self.assertEqual(reason, "learned_daily_order_limit_reached")
        _, reason = ledger.apply_limits(order, _buy(), 78.0, AccountSnapshot(130, 130, 130), {}, core, 0, 135.0)
        self.assertEqual(reason, "learned_daily_loss_limit_reached")
        _, reason = ledger.apply_limits(order, _buy(), 78.0, SMALL, {}, limits, 0, 135.0)
        self.assertNotEqual(reason, "")  # legacy limits still bind every non-core order


class KisExchangeRoutingTests(unittest.TestCase):
    def test_arca_etf_routes_to_amex_and_others_stay_nasdaq(self):
        credentials = KISCredentials("k", "s", "1")
        self.assertEqual(price_exchange(credentials, "SPYM"), "AMS")
        self.assertEqual(order_exchange(credentials, "spym"), "AMEX")
        self.assertEqual(price_exchange(credentials, "AAPL"), "NAS")
        self.assertEqual(order_exchange(credentials, "AAPL"), "NASD")

    def test_non_nasdaq_credentials_are_never_overridden(self):
        credentials = KISCredentials("k", "s", "1", order_exchange_code="NYSE", price_exchange_code="NYS")
        self.assertEqual(order_exchange(credentials, "SPYM"), "NYSE")
        self.assertEqual(price_exchange(credentials, "SPYM"), "NYS")


class SettingsToggleTests(unittest.TestCase):
    def test_toggles_round_trip_and_reach_strategy(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "trading_config.json"
            save_settings(TradingSettings(etf_core_mode_enabled=True, phase1_guard_enabled=True), path)
            loaded = load_or_create_settings(path)
        self.assertTrue(loaded.etf_core_mode_enabled)
        self.assertTrue(loaded.phase1_guard_enabled)
        config = apply_settings_to_app_config(AppConfig(mode="dry_run"), loaded)
        self.assertTrue(config.strategy.etf_core_mode_enabled)
        self.assertTrue(config.strategy.phase1_guard_enabled)
        off = apply_settings_to_app_config(AppConfig(mode="dry_run"), settings_from_dict({}))
        self.assertFalse(off.strategy.etf_core_mode_enabled)
        self.assertFalse(off.strategy.phase1_guard_enabled)

    def test_web_app_exposes_both_toggles(self):
        assets = Path(__file__).resolve().parents[1] / "nasdaq_auto_trader" / "web_assets"
        page = (assets / "app.js").read_text(encoding="utf-8")
        self.assertIn("etf_core_mode_enabled", page)
        self.assertIn("phase1_guard_enabled", page)
        self.assertIn("ETF 코어 모드 (SPYM 저회전 보유)", page)
        self.assertIn("Phase 1 출혈 차단 필터", page)
        self.assertIn("strategy-modes-form", page)


class AutomaticCoreEndToEndTests(unittest.TestCase):
    def _run(self, enabled, positions=None, account=SMALL):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = StrategyArtifactPaths.from_root(root / "artifacts")
            _write_paper_strategy(paths)
            settings = TradingSettings(auto_symbol_selection_enabled=True, max_daily_buy_count=10,
                                       etf_core_mode_enabled=enabled, stop_loss_rate=3, take_profit_rate=1,
                                       quant_risk_chandelier_exit_enabled=False,
                                       quant_risk_small_account_tier_enabled=False)
            market = _CoreMarketData(account=account, positions=positions or {})
            base = AppConfig(mode="dry_run", strategy=compact_strategy_config(), risk=RiskConfig())
            config = apply_settings_to_app_config(base, settings)
            engine = TradingEngine(config, broker=_AcceptedBroker(), market_data=market,
                                   trading_settings=settings, strategy_artifact_paths=paths,
                                   automatic_order_guard=_guard(paths, root),
                                   trading_session_state=TradingSessionState(),
                                   clock=lambda: AUTO_TEST_NOW)
            results = engine.run_once()
            return results, engine.last_selection_report

    def _orders(self, results):
        return [(r["symbol"], r["order"]) for r in results if r.get("order") is not None]

    def test_default_risk_small_account_buys_one_spym_share(self):
        results, report = self._run(True)
        self.assertEqual(report.selected_symbols, ("SPYM",))
        orders = self._orders(results)
        self.assertEqual([(s, o.side, o.qty) for s, o in orders], [("SPYM", "buy", 1.0)])

    def test_held_small_cap_keeps_legacy_protective_exit(self):
        # 252 is through the winners-run target (3x the 3% stop). ETF core mode
        # must still let that profit exit sell a non-core holding.
        results, _ = self._run(True, {"AAPL": Position("AAPL", 1, 252.0, 230.0)})
        aapl = [r for r in results if r["symbol"] == "AAPL"][0]
        self.assertEqual(aapl["decision"].action, "sell")
        self.assertIn("fixed_take_profit", aapl["decision"].reasons)
        self.assertNotIn("SPYM", [s for s, o in self._orders(results) if o.side == "buy"])

    def test_held_small_cap_is_kept_and_no_new_small_cap_buy(self):
        held = {"AAPL": Position("AAPL", 1, 239.0, 239.0)}
        results, _ = self._run(True, held, AccountSnapshot(135.0, 374.0, 135.0))
        buys = [s for s, o in self._orders(results) if o.side == "buy"]
        self.assertEqual(buys, ["SPYM"])
        aapl = [r for r in results if r["symbol"] == "AAPL"]
        self.assertTrue(aapl)
        self.assertNotIn("etf_core_symbol_blocked", aapl[0]["decision"].reasons)

    def test_disabled_mode_never_considers_spym(self):
        results, report = self._run(False)
        self.assertNotIn("SPYM", report.selected_symbols)
        self.assertNotIn("SPYM", [s for s, _ in self._orders(results)])


if __name__ == "__main__":
    unittest.main()
