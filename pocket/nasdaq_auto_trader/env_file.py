"""Allowlisted dotenv reader shared by the web app and packaged entry.

This used to live in the desktop launcher. Credential loading must not depend
on Tkinter.
"""
from __future__ import annotations

from pathlib import Path

ENV_KEYS = {
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "ALPACA_DATA_FEED",
    "KIS_APP_KEY",
    "KIS_APP_SECRET",
    "KIS_ACCOUNT_NO",
    "KIS_ACCOUNT_PRODUCT_CODE",
    "KIS_ORDER_EXCHANGE_CODE",
    "KIS_PRICE_EXCHANGE_CODE",
    "KIS_CURRENCY",
    "NASDAQ_AUTO_TRADER_ALLOW_LIVE",
}


def read_dotenv(path: Path) -> dict[str, str]:
    """Return allowlisted keys from a dotenv file. Missing files are empty."""

    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()

        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        key = key.strip()
        if key not in ENV_KEYS:
            continue

        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values
