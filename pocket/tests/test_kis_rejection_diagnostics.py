import json
from io import BytesIO
from urllib.request import Request
from urllib.response import addinfourl

import pytest

from nasdaq_auto_trader.brokers.common import BrokerOrderRejected, BrokerRequestError
from nasdaq_auto_trader.brokers.kis_client import KISClient, KISCredentials
from nasdaq_auto_trader.pocket_health import HealthLog

ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
SECRET_ACCOUNT = "87654321"
SECRET_KEY = "live-app-key-value"
SECRET_TOKEN = "live-access-token-value"


class DiagnosticClient(KISClient):
    def _ensure_token(self) -> None:
        self._access_token = SECRET_TOKEN


def make_client() -> DiagnosticClient:
    client = DiagnosticClient(KISCredentials(SECRET_KEY, "live-app-secret-value", SECRET_ACCOUNT, paper=False))
    client._access_token = SECRET_TOKEN
    return client


def order_request() -> Request:
    return Request(
        "https://example.test" + ORDER_PATH,
        data=json.dumps({
            "CANO": SECRET_ACCOUNT,
            "ACNT_PRDT_CD": "01",
            "OVRS_EXCG_CD": "AMEX",
            "PDNO": "SPYM",
            "ORD_QTY": "1",
            "OVRS_ORD_UNPR": "85.73",
            "SLL_TYPE": "",
            "ORD_DVSN": "00",
        }).encode(),
        method="POST",
        headers={"tr_id": "TTTT1002U"},
    )


def kis_response(payload: dict, status: int = 200) -> addinfourl:
    body = json.dumps(payload, ensure_ascii=False).encode()
    return addinfourl(BytesIO(body), {}, "https://example.test" + ORDER_PATH, status)


def test_rt_cd_failure_preserves_sanitized_rejection_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    client = make_client()
    payload = {
        "rt_cd": "1",
        "msg_cd": "APBK0918",
        "msg1": f"주문가능금액이 부족합니다 CANO={SECRET_ACCOUNT} appkey={SECRET_KEY}",
        "CANO": SECRET_ACCOUNT,
        "output": {},
    }
    monkeypatch.setattr(
        "nasdaq_auto_trader.brokers.kis_auth.urlopen",
        lambda *args, **kwargs: kis_response(payload),
    )

    with pytest.raises(BrokerOrderRejected) as raised:
        client._open_json(order_request(), "KIS API")

    error = raised.value
    text = str(error)
    diagnostics = error.diagnostics
    assert error.code == "APBK0918"
    assert diagnostics["rt_cd"] == "1"
    assert diagnostics["msg_cd"] == "APBK0918"
    assert "주문가능금액이 부족합니다" in diagnostics["msg1"]
    assert diagnostics["http_status"] == 200
    assert diagnostics["endpoint"] == ORDER_PATH
    assert diagnostics["symbol"] == "SPYM"
    assert diagnostics["exchange"] == "AMEX"
    assert diagnostics["side"] == "buy"
    for secret in (SECRET_ACCOUNT, SECRET_KEY, SECRET_TOKEN, "live-app-secret-value", "CANO"):
        assert secret not in text
        assert secret not in json.dumps(diagnostics)
    assert "01" not in diagnostics.values()


def test_apbk1672_rt_cd_7_is_classified_as_order_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    client = make_client()
    payload = {
        "rt_cd": "7",
        "msg_cd": "APBK1672",
        "msg1": "해외ETP 거래 미신청계좌는 해외ETP 거래가 불가합니다",
        "output": {},
    }
    monkeypatch.setattr(
        "nasdaq_auto_trader.brokers.kis_auth.urlopen",
        lambda *args, **kwargs: kis_response(payload),
    )
    with pytest.raises(BrokerOrderRejected) as raised:
        client._open_json(order_request(), "KIS API")
    assert raised.value.code == "APBK1672"
    assert raised.value.diagnostics["rt_cd"] == "7"
    assert raised.value.diagnostics["symbol"] == "SPYM"


def test_gateway_failure_keeps_codes_without_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    client = make_client()
    payload = {
        "rt_cd": "1",
        "msg_cd": "EGW00123",
        "msg1": f"기간이 만료된 token 입니다 {SECRET_TOKEN}",
    }
    monkeypatch.setattr(
        "nasdaq_auto_trader.brokers.kis_auth.urlopen",
        lambda *args, **kwargs: kis_response(payload),
    )

    with pytest.raises(BrokerRequestError) as raised:
        client._open_json(order_request(), "KIS API")

    assert type(raised.value) is BrokerRequestError
    assert raised.value.diagnostics["msg_cd"] == "EGW00123"
    assert "EGW00123" in str(raised.value)
    assert SECRET_TOKEN not in str(raised.value)
    assert SECRET_ACCOUNT not in json.dumps(raised.value.diagnostics)


def test_health_log_persists_broker_diagnostics_without_secrets(tmp_path) -> None:
    error = BrokerRequestError(
        "KIS API error",
        diagnostics={
            "rt_cd": "1",
            "msg_cd": "APBK0918",
            "msg1": "rejected",
            "CANO": SECRET_ACCOUNT,
            "appkey": SECRET_KEY,
            "symbol": "SPYM",
            "exchange": "AMEX",
            "side": "buy",
            "endpoint": ORDER_PATH,
            "http_status": 200,
        },
    )
    log = HealthLog(tmp_path / "operational-errors.jsonl")
    log.error("trading", error)
    saved = json.loads((tmp_path / "operational-errors.jsonl").read_text(encoding="utf-8"))
    dumped = json.dumps(saved)
    assert saved["broker"]["msg_cd"] == "APBK0918"
    assert saved["broker"]["symbol"] == "SPYM"
    assert SECRET_ACCOUNT not in dumped
    assert SECRET_KEY not in dumped
    assert "CANO" not in dumped
    assert "appkey" not in dumped
