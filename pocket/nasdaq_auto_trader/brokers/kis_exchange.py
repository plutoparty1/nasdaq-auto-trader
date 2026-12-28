"""Per-symbol KIS exchange routing for non-Nasdaq core ETFs.

KIS uses different codes for quotes (EXCD: NAS/NYS/AMS) and orders
(OVRS_EXCG_CD: NASD/NYSE/AMEX). The client is configured for Nasdaq; the ETF
core whitelist includes NYSE Arca ETFs (KIS "AMEX"/"AMS"), which must be routed
explicitly. Every other symbol keeps the configured credentials exchange.
"""
from __future__ import annotations

from typing import Final

# symbol -> (quote EXCD, order OVRS_EXCG_CD)
SYMBOL_EXCHANGES: Final = {
    "SPYM": ("AMS", "AMEX"),
    "SPLG": ("AMS", "AMEX"),
    "VOO": ("AMS", "AMEX"),
    "IVV": ("AMS", "AMEX"),
    "SPY": ("AMS", "AMEX"),
    "SCHB": ("AMS", "AMEX"),
    "SCHG": ("AMS", "AMEX"),
    "SCHD": ("AMS", "AMEX"),
    "XLF": ("AMS", "AMEX"),
    "XLE": ("AMS", "AMEX"),
    "XLK": ("AMS", "AMEX"),
    "QQQM": ("NAS", "NASD"),
    "QQQ": ("NAS", "NASD"),
}


def _override(symbol: str):
    return SYMBOL_EXCHANGES.get(str(symbol).strip().upper())


def price_exchange(credentials, symbol: str) -> str:
    override = _override(symbol)
    if override is not None and credentials.price_exchange_code == "NAS":
        return override[0]
    return credentials.price_exchange_code


def order_exchange(credentials, symbol: str) -> str:
    override = _override(symbol)
    if override is not None and credentials.order_exchange_code == "NASD":
        return override[1]
    return credentials.order_exchange_code
