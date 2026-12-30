from dataclasses import replace

from nasdaq_auto_trader.config import load_config
from nasdaq_auto_trader.overseas_etp import (
    filter_overseas_etp_buy_candidates,
    overseas_etp_buy_blocked,
    overseas_etp_buys_allowed,
)
from nasdaq_auto_trader.strategy_config import StrategyConfig


def test_allow_overseas_etp_buys_defaults_off_and_keeps_skip() -> None:
    strategy = StrategyConfig()
    assert strategy.allow_overseas_etp_buys is False
    assert overseas_etp_buys_allowed(strategy) is False
    assert overseas_etp_buy_blocked(strategy, "SPYM")
    assert filter_overseas_etp_buy_candidates(("SPYM", "AAPL"), strategy) == ("AAPL",)


def test_allow_overseas_etp_buys_true_restores_etp_candidates() -> None:
    strategy = replace(StrategyConfig(), allow_overseas_etp_buys=True)
    assert overseas_etp_buys_allowed(strategy) is True
    assert not overseas_etp_buy_blocked(strategy, "SPYM")
    assert filter_overseas_etp_buy_candidates(("SPYM", "AAPL"), strategy) == ("SPYM", "AAPL")


def test_config_loader_reads_allow_overseas_etp_buys(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        '{"mode":"dry_run","broker":"alpaca","symbols":["AAPL"],'
        '"strategy":{"allow_overseas_etp_buys": true}}',
        encoding="utf-8",
    )
    loaded = load_config(path, environ={})
    assert loaded.strategy.allow_overseas_etp_buys is True
    omitted = tmp_path / "omitted.json"
    omitted.write_text('{"mode":"dry_run","broker":"alpaca","symbols":["AAPL"]}', encoding="utf-8")
    assert load_config(omitted, environ={}).strategy.allow_overseas_etp_buys is False
