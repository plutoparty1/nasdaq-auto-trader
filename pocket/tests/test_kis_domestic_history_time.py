from datetime import UTC,datetime
from nasdaq_auto_trader.brokers.kis_history import history_submitted_at


def test_domestic_order_clock_uses_korea_instead_of_new_york():
    row={'ovrs_excg_cd':'NASD','ord_dt':'20261012','ord_tmd':'224012',
         'dmst_ord_dt':'20261012','thco_ord_tmd':'224012'}
    assert history_submitted_at(row)==datetime(2026,10,12,13,40,12,tzinfo=UTC)


def test_domestic_midnight_maps_to_previous_us_market_date():
    row={'ovrs_excg_cd':'NASD','ord_dt':'20261012','ord_tmd':'111000',
         'dmst_ord_dt':'20261013','thco_ord_tmd':'001000'}
    assert history_submitted_at(row)==datetime(2026,10,12,15,10,tzinfo=UTC)


def test_partial_domestic_clock_fails_closed_instead_of_guessing_local_time():
    row={'ovrs_excg_cd':'NASD','ord_dt':'20261012','ord_tmd':'094012','dmst_ord_dt':'20261012'}
    assert history_submitted_at(row) is None
