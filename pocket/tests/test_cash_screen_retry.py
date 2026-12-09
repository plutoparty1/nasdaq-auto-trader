from decimal import Decimal
from types import SimpleNamespace

import pytest

from nasdaq_auto_trader.brokers import kis_cash_universe
from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.brokers.kis_cash_universe import KISCashUniverseMixin
from nasdaq_auto_trader.engine_errors import PreOrderCycleError


def page(*rows, total=None):
    return {
        "output1": {"trec": str(len(rows) if total is None else total)},
        "output2": [{"symb": symbol, "last": price, "tvol": "100", "e_ordyn": "1"}
                    for symbol, price in rows],
    }


class ScriptedSearch(KISCashUniverseMixin):
    credentials = SimpleNamespace(price_exchange_code="NAS", order_exchange_code="NASD")

    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def _request(self, method, path, *, tr_id, params):
        assert (method, path, tr_id) == ("GET", kis_cash_universe.SEARCH_PATH,
                                          kis_cash_universe.SEARCH_TR_ID)
        self.calls.append((Decimal(params["CO_ST_PRICECUR"]), Decimal(params["CO_EN_PRICECUR"])))
        return next(self.responses)


ROOT_BIN = (Decimal("0.0001"), Decimal("10"))
LEFT_BIN = (Decimal("0.0001"), Decimal("5"))
RIGHT_BIN = (Decimal("5.0001"), Decimal("10"))
MOVING_PASS = (
    page(("A", "4.99"), total=3),
    page(("A", "4.99"), ("FIRST_PASS_ONLY", "4.50")),
    page(("A", "5.01")),
)
MEMBERS = {"A", "B", "FIRST_PASS_ONLY"}


def test_cross_bin_move_restarts_whole_snapshot_and_discards_first_pass():
    client = ScriptedSearch((*MOVING_PASS,
                             page(("A", "5.03"), total=2),
                             page(("B", "4.75")),
                             page(("A", "5.03"))))
    rows = client.get_cash_price_universe(MEMBERS, 10)
    assert [(row["symbol"], row["price"]) for row in rows] == [("A", 5.03), ("B", 4.75)]
    assert client.calls == [ROOT_BIN, LEFT_BIN, RIGHT_BIN] * 2


def test_repeated_cross_bin_move_does_not_publish_partial_results():
    client = ScriptedSearch(MOVING_PASS * 2)
    with pytest.raises(BrokerRequestError, match="^cash_screen_duplicate_symbol$"):
        client.get_cash_price_universe(MEMBERS, 10)
    assert client.calls == [ROOT_BIN, LEFT_BIN, RIGHT_BIN] * 2


def test_retry_shares_request_ceiling_with_original_pass(monkeypatch):
    monkeypatch.setattr(kis_cash_universe, "MAX_SEARCH_REQUESTS", 4)
    client = ScriptedSearch((*MOVING_PASS, page(("A", "5.03"), total=2)))
    with pytest.raises(BrokerRequestError, match="^cash_screen_incomplete_request_limit$"):
        client.get_cash_price_universe(MEMBERS, 10)
    assert client.calls == [ROOT_BIN, LEFT_BIN, RIGHT_BIN, ROOT_BIN]


def test_deadline_is_checked_before_first_request_of_retry():
    client = ScriptedSearch(MOVING_PASS)

    def deadline_check():
        if len(client.calls) == 3:
            raise PreOrderCycleError("market_data_deadline")

    client.cash_screen_deadline_check = deadline_check
    with pytest.raises(PreOrderCycleError, match="market_data_deadline"):
        client.get_cash_price_universe(MEMBERS, 10)
    assert client.calls == [ROOT_BIN, LEFT_BIN, RIGHT_BIN]


def test_duplicate_in_one_response_is_malformed_and_never_retried():
    client = ScriptedSearch((page(("A", "4.99"), ("A", "5.01")),))
    with pytest.raises(BrokerRequestError, match="^cash_screen_row_invalid$"):
        client.get_cash_price_universe(MEMBERS, 10)
    assert client.calls == [ROOT_BIN]
