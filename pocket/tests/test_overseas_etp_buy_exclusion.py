from dataclasses import replace
from pathlib import Path

import nasdaq_auto_trader.automatic_selection as selection
from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest
from nasdaq_auto_trader.overseas_etp import (
    filter_overseas_etp_buy_candidates,
    is_overseas_etp,
    overseas_etp_buy_blocked,
    overseas_etp_buys_allowed,
)
from nasdaq_auto_trader.strategy_config import StrategyConfig
from tests.test_auto_symbol_engine import AUTO_TEST_NOW, _write_paper_strategy
from tests.test_automatic_entry_eligibility import MarketData, price_bars


def test_default_account_excludes_overseas_etp_and_keeps_nasdaq_stocks() -> None:
    strategy = StrategyConfig()
    assert overseas_etp_buys_allowed(strategy) is False
    assert is_overseas_etp("SPYM")
    assert is_overseas_etp("SCHB")
    assert is_overseas_etp("QQQ")
    assert is_overseas_etp("SPY")
    assert not is_overseas_etp("AAPL")
    assert not is_overseas_etp("MSFT")
    assert overseas_etp_buy_blocked(strategy, "SPYM")
    assert not overseas_etp_buy_blocked(strategy, "AAPL")
    assert filter_overseas_etp_buy_candidates(
        ("SPYM", "AAPL", "SCHB", "MSFT", "QQQ"), strategy,
    ) == ("AAPL", "MSFT")


def test_small_account_selection_does_not_route_to_overseas_etp(tmp_path: Path) -> None:
    paths = StrategyArtifactPaths.from_root(tmp_path)
    _write_paper_strategy(paths, top_n=1)
    strategy = replace(
        StrategyConfig(),
        quant_risk_upgrade_enabled=True,
        quant_risk_small_account_tier_enabled=True,
    )
    bars = {
        "AAPL": price_bars("AAPL", [200.] * 180 + [50. + i for i in range(40)]),
        "MSFT": price_bars("MSFT", [100. + i * .2 for i in range(220)]),
        "SPYM": price_bars("SPYM", [80. + i * .1 for i in range(220)]),
        "SCHB": price_bars("SCHB", [28. + i * .05 for i in range(220)]),
    }
    request = selection.AutomaticSelectionRequest(
        AppConfig(strategy=strategy),
        MarketData(bars),
        paths,
        AUTO_TEST_NOW,
        entry_context=selection.EntryEligibilityContext(AccountSnapshot(135, 135, 135), {}),
    )
    result = selection.prepare_automatic_selection(request)
    selected = set(result.report.selected_symbols)
    assert "SPYM" not in selected
    assert "SCHB" not in selected
    assert "small_account_tier_selection" not in result.report.warnings
    assert selected <= {"AAPL", "MSFT"}


def test_held_overseas_etp_is_not_removed_from_monitor_symbols() -> None:
    selected = filter_overseas_etp_buy_candidates(("SPYM", "AAPL"), StrategyConfig())
    positions = {"SPYM": object()}
    symbols = [*positions, *(symbol for symbol in selected if symbol not in positions)]
    assert symbols == ["SPYM", "AAPL"]
    sell = OrderRequest("SPYM", "sell", qty=1)
    assert sell.side == "sell"
    assert overseas_etp_buy_blocked(StrategyConfig(), sell.symbol)
