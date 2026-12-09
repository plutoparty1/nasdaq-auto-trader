"""Read-only, complete price screening, independent of liquidity rankings."""
from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from math import isfinite

from .common import BrokerRequestError

SEARCH_PATH = "/uapi/overseas-price/v1/quotations/inquire-search"
SEARCH_TR_ID = "HHDFS76410000"
PRICE_UNIT = Decimal("0.0001")
MAX_SEARCH_REQUESTS = 128


class KISCashUniverseMixin:
    def get_cash_price_universe(self, universe: set[str], max_price: float) -> list[dict]:
        """Split truncated price ranges until every matching record is returned.

        A missing total, saturated single-price range, malformed response or
        request ceiling is an error, never a successfully completed universe.
        One cross-bin duplicate restarts the entire scan within the same request
        ceiling and deadline, since prices can move between sequential queries.
        Prices are screening references; order planning still requires a new ask.
        """
        if (self.credentials.price_exchange_code != "NAS"
                or self.credentials.order_exchange_code != "NASD"):
            raise BrokerRequestError("kis_exchange_identity_mismatch")
        if not isfinite(max_price) or max_price < 0:
            raise BrokerRequestError("cash_screen_budget_invalid")
        upper = int((Decimal(str(max_price)) / PRICE_UNIT).to_integral_value(rounding=ROUND_FLOOR))
        if upper < 1:
            return []
        pending, found, calls = [(1, upper)], {}, 0
        restarted = False
        while pending:
            if calls >= MAX_SEARCH_REQUESTS:
                raise BrokerRequestError("cash_screen_incomplete_request_limit")
            low, high = pending.pop()
            params = {"AUTH": "", "EXCD": "NAS", "KEYB": ""}
            for name in ("PRICECUR", "RATE", "VALX", "SHAR", "VOLUME", "AMT", "EPS", "PER"):
                params.update({"CO_YN_" + name: "", "CO_ST_" + name: "", "CO_EN_" + name: ""})
            params.update(CO_YN_PRICECUR="1", CO_ST_PRICECUR=str(low * PRICE_UNIT),
                          CO_EN_PRICECUR=str(high * PRICE_UNIT))
            check = getattr(self, "cash_screen_deadline_check", None)
            if check:
                check()
            payload = self._request("GET", SEARCH_PATH, tr_id=SEARCH_TR_ID, params=params)
            calls += 1
            rows, meta = payload.get("output2"), payload.get("output1")
            if isinstance(meta, list) and len(meta) == 1:
                meta = meta[0]
            if not isinstance(rows, list) or not isinstance(meta, dict):
                raise BrokerRequestError("cash_screen_response_invalid")
            try:
                total = int(str(meta["trec"]).replace(",", ""))
            except (KeyError, TypeError, ValueError) as exc:
                raise BrokerRequestError("cash_screen_total_missing") from exc
            if total < len(rows) or total < 0 or len(rows) > 10000:
                raise BrokerRequestError("cash_screen_count_invalid")
            parsed, seen = [], set()
            for row in rows:
                if not isinstance(row, dict):
                    raise BrokerRequestError("cash_screen_row_invalid")
                symbol = str(row.get("symb", "")).strip().upper()
                try:
                    price = Decimal(str(row["last"]).replace(",", ""))
                    volume = float(str(row.get("tvol") or 0).replace(",", ""))
                except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
                    raise BrokerRequestError("cash_screen_price_invalid") from exc
                if (not symbol or symbol in seen or not price.is_finite()
                        or not low * PRICE_UNIT <= price <= high * PRICE_UNIT
                        or not isfinite(volume) or volume < 0):
                    raise BrokerRequestError("cash_screen_row_invalid")
                seen.add(symbol)
                if symbol in universe:
                    parsed.append({"symbol": symbol, "price": float(price),
                                   "volume": volume, "broker_tradeable": str(row.get("e_ordyn", ""))})
            more = str(payload.get("tr_cont") or getattr(self, "_last_tr_cont", "")).upper() in {"M", "F"}
            if total > len(rows) or more:
                if low == high:
                    raise BrokerRequestError("cash_screen_incomplete_single_price")
                middle = (low + high) // 2
                pending.extend(((middle + 1, high), (low, middle)))
                continue
            if any(row["symbol"] in found for row in parsed):
                if restarted:
                    raise BrokerRequestError("cash_screen_duplicate_symbol")
                # Do not merge two inconsistent observations or reuse any bin
                # from this pass. Keep the call count and caller deadline.
                restarted = True
                found.clear()
                pending = [(1, upper)]
                continue
            found.update((row["symbol"], row) for row in parsed)
        return [found[symbol] for symbol in sorted(found)]
