from pathlib import Path

from nasdaq_auto_trader.brokers.kis_client import KISCredentials
from nasdaq_auto_trader.brokers.kis_exchange import order_exchange, price_exchange
from nasdaq_auto_trader.brokers.kis_order import KISOrderMixin
from nasdaq_auto_trader.models import AccountSnapshot, OrderRequest, Position


class CapturingKISOrderClient(KISOrderMixin):
    def __init__(self, lease_path: Path) -> None:
        self.credentials = KISCredentials("app", "secret", "12345678")
        self._broker_lease_path = lease_path
        self._broker_live_lease = None
        self.account_fingerprint = "test-account"
        self.posted_body: dict[str, str] | None = None

    def get_account(self, refresh: bool = False) -> AccountSnapshot:
        return AccountSnapshot(cash=1_000, equity=1_000, buying_power=1_000)

    def get_overseas_buying_power(self, symbol: str, order_price: float | None = None) -> float:
        return 1_000.0

    def get_latest_price(self, symbol: str) -> float:
        return 85.731

    def list_positions(self, refresh: bool = False) -> dict[str, Position]:
        return {}

    def _request(self, method, path, tr_id, params=None, body=None):
        self.posted_body = body
        return {"rt_cd": "0"}


def test_spym_quote_and_order_exchange_codes_follow_kis_arca_mapping() -> None:
    credentials = KISCredentials("app", "secret", "12345678")
    assert price_exchange(credentials, "SPYM") == "AMS"
    assert order_exchange(credentials, "SPYM") == "AMEX"
    assert order_exchange(credentials, "AAPL") == "NASD"


def test_spym_buy_posts_amex_limit_order_with_two_decimal_price(tmp_path: Path) -> None:
    client = CapturingKISOrderClient(tmp_path / "broker.lock")
    client.submit_order(OrderRequest("SPYM", "buy", qty=1, limit_price=85.731))
    assert client.posted_body is not None
    assert client.posted_body["PDNO"] == "SPYM"
    assert client.posted_body["OVRS_EXCG_CD"] == "AMEX"
    assert client.posted_body["ORD_DVSN"] == "00"
    assert client.posted_body["ORD_QTY"] == "1"
    assert client.posted_body["OVRS_ORD_UNPR"] == "85.74"
    assert client.posted_body["SLL_TYPE"] == ""
