"""Verified historical charges, not a tariff or a promise about future fees."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path

from .market_hours import EASTERN


class FeeObservationError(ValueError):
    pass


def decimal_field(row, name, *, signed=False):
    value = row.get(name)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise FeeObservationError("fee_field_missing:" + name)
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise FeeObservationError("fee_field_invalid:" + name) from exc
    if not result.is_finite() or (not signed and result < 0):
        raise FeeObservationError("fee_field_invalid:" + name)
    return result


def date_field(row, name):
    value = row.get(name)
    if not isinstance(value, str) or len(value) != 8 or not value.isdigit():
        raise FeeObservationError("fee_date_invalid:" + name)
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise FeeObservationError("fee_date_invalid:" + name) from exc


def rows(dataset, key):
    if not isinstance(dataset, dict) or dataset.get("complete") is not True:
        raise FeeObservationError("fee_pages_incomplete")
    pages = dataset.get("pages")
    if not isinstance(pages, list) or not pages:
        raise FeeObservationError("fee_pages_missing")
    result = []
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get(key), list):
            raise FeeObservationError("fee_rows_invalid")
        if any(not isinstance(row, dict) for row in page[key]):
            raise FeeObservationError("fee_rows_invalid")
        result.extend(page[key])
    return result


@dataclass(frozen=True)
class FeeObservations:
    checked_at: datetime
    account_digest: str
    trades: tuple[dict, ...]
    total_charges: Decimal
    realized_charges: Decimal
    realized_net: Decimal
    domestic_rate_upper: Decimal
    foreign_sell_floor: Decimal
    evidence_digest: str
    sale_reconciliation: tuple[dict, ...] = ()

    def fresh(self, now):
        return timedelta(0) <= now - self.checked_at <= timedelta(hours=48)

    def paid_buy_cost(self, symbol, quantity, entry_price, entry_date=None):
        if entry_date is None:
            return None
        matches = [row for row in self.trades if row["symbol"] == symbol and row["side"] == "buy"
                   and Decimal(row["quantity"]) == Decimal(str(quantity))
                   and abs(Decimal(row["price"]) - Decimal(str(entry_price))) < Decimal("0.000001")
                   and (entry_date is None or row["trade_date"] == entry_date)]
        # Ambiguous same-price reentries must use the estimate, not adopt a fee.
        return Decimal(matches[0]["charges"]) if len(matches) == 1 else None

    def summary(self):
        return {"source": "KIS settled transaction charges reconciled to settlement amounts and realized summary",
                "checked_at": self.checked_at.isoformat(), "trades": len(self.trades),
                "actual_charges_usd": str(self.total_charges), "realized_charges_usd": str(self.realized_charges),
                "realized_net_usd": str(self.realized_net), "evidence_digest": self.evidence_digest,
                "realized_cost_scope": "broker reported realized-sale costs; not the sum of all purchase and sale charges",
                "settled_sale_groups_reconciled": len(self.sale_reconciliation),
                "future_costs": "estimated separately; historical observations do not establish an account tariff"}


def parse_fee_observations(payload, account_digest, now):
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1
            or payload.get("account_digest") != account_digest or payload.get("scope") != "NASD/USD"):
        raise FeeObservationError("fee_account_or_schema_mismatch")
    try:
        checked = datetime.fromisoformat(payload["checked_at"])
        start, end = date_field(payload, "query_from"), date_field(payload, "query_to")
    except (ValueError, KeyError, TypeError) as exc:
        raise FeeObservationError("fee_window_invalid") from exc
    if (checked.tzinfo is None or now.tzinfo is None or checked > now or start > end
            or (end - start).days != 29 or end != checked.astimezone(EASTERN).date()):
        raise FeeObservationError("fee_window_invalid")
    trades = []
    upper = Decimal(0)
    foreign = Decimal(0)
    for row in rows(payload.get("transactions"), "output1"):
        symbol = row.get("pdno")
        if not isinstance(symbol, str) or not symbol.strip() or row.get("crcy_cd") != "USD":
            raise FeeObservationError("fee_trade_identity_invalid")
        traded, settled = date_field(row, "trad_dt"), date_field(row, "sttl_dt")
        if not start <= traded <= end or settled < traded:
            raise FeeObservationError("fee_trade_date_invalid")
        if settled > checked.astimezone(EASTERN).date():
            continue  # Pending settlement is not actual settled-charge evidence.
        side = {"01": "sell", "02": "buy"}.get(row.get("sll_buy_dvsn_cd"))
        qty, price, amount = (decimal_field(row, key) for key in ("ccld_qty", "ft_ccld_unpr2", "tr_frcr_amt2"))
        domestic, other, settlement = (decimal_field(row, key) for key in ("dmst_frcr_fee1", "frcr_fee1", "frcr_excc_amt_1"))
        if not side or min(qty, price, amount) <= 0 or abs(qty * price - amount) > Decimal("0.005001"):
            raise FeeObservationError("fee_trade_amount_invalid")
        charges = domestic + other
        delta = settlement - amount if side == "buy" else amount - settlement
        if abs(delta - charges) > Decimal("0.00001"):
            raise FeeObservationError("fee_settlement_mismatch")
        upper = max(upper, (domestic + Decimal("0.01")) / (qty * price))
        if side == "sell":
            foreign = max(foreign, other)
        trades.append({"symbol": symbol, "side": side, "trade_date": traded.isoformat(),
                       "settlement_date": settled.isoformat(), "quantity": str(qty), "price": str(price),
                       "amount": str(amount), "charges": str(charges), "domestic": str(domestic), "foreign": str(other)})
    if not trades:
        raise FeeObservationError("fee_settled_records_missing")
    profit_rows = rows(payload.get("profits"), "output1")
    summaries = list({json.dumps(row, sort_keys=True): row for row in rows(payload.get("profits"), "output2")}.values())
    if len(summaries) != 1:
        raise FeeObservationError("fee_profit_summary_missing")
    bought = sold = charges = net = Decimal(0)
    for row in profit_rows:
        if row.get("ovrs_excg_cd") != "NASD":
            raise FeeObservationError("fee_profit_exchange_invalid")
        if not isinstance(row.get("ovrs_pdno"), str) or not row["ovrs_pdno"].strip():
            raise FeeObservationError("fee_profit_identity_invalid")
        if not start <= date_field(row, "trad_day") <= end:
            raise FeeObservationError("fee_profit_date_invalid")
        b, s, f, n = (decimal_field(row, key, signed=key == "ovrs_rlzt_pfls_amt") for key in (
            "frcr_pchs_amt1", "frcr_sll_amt_smtl1", "stck_sll_tlex", "ovrs_rlzt_pfls_amt"))
        if abs(s - b - f - n) > Decimal("0.00001"):
            raise FeeObservationError("fee_profit_net_mismatch")
        quantity, price = decimal_field(row, "slcl_qty"), decimal_field(row, "avg_sll_unpr")
        if min(quantity, price, s) <= 0 or abs(quantity * price - s) > Decimal("0.005001"):
            raise FeeObservationError("fee_profit_sale_amount_invalid")
        bought += b; sold += s; charges += f; net += n
    total = summaries[0]
    for key, expected in (("stck_buy_amt_smtl", bought), ("stck_sll_amt_smtl", sold),
                          ("smtl_fee1", charges), ("ovrs_rlzt_pfls_tot_amt", net)):
        if abs(decimal_field(total, key, signed=key == "ovrs_rlzt_pfls_tot_amt") - expected) > Decimal("0.00001"):
            raise FeeObservationError("fee_profit_total_mismatch")
    # stck_sll_tlex is a realized-sale cost field, not a universal round-trip
    # fee total. KIS may include purchase costs in some realized rows and omit
    # them in others. Cash settlement above proves each leg's actual charges.
    # Align only settled sales on symbol AND trade date; equal window buy/sell
    # quantities do not establish lot ownership or an all-settled round trip.
    reconciliation = []
    keys = sorted({(row["symbol"], row["trade_date"]) for row in trades if row["side"] == "sell"})
    for symbol, traded in keys:
        legs = [row for row in trades if row["symbol"] == symbol and row["side"] == "sell" and row["trade_date"] == traded]
        sq = sum((Decimal(row["quantity"]) for row in legs), Decimal(0))
        realized = [row for row in profit_rows if row.get("ovrs_pdno") == symbol
                    and date_field(row, "trad_day").isoformat() == traded]
        if sum((decimal_field(row, "slcl_qty") for row in realized), Decimal(0)) != sq:
            raise FeeObservationError("fee_closed_quantity_mismatch")
        if abs(sum((Decimal(row["amount"]) for row in legs), Decimal(0)) -
               sum((decimal_field(row, "frcr_sll_amt_smtl1") for row in realized), Decimal(0))) > Decimal("0.005001"):
            raise FeeObservationError("fee_sale_amount_mismatch")
        sale_fees = sum((Decimal(row["charges"]) for row in legs), Decimal(0))
        realized_fees = sum((decimal_field(row, "stck_sll_tlex") for row in realized), Decimal(0))
        if realized_fees + Decimal("0.00001") < sale_fees:
            raise FeeObservationError("fee_sale_charges_mismatch")
        reconciliation.append({"symbol": symbol, "trade_date": traded, "quantity": str(sq),
            "settled_sale_charges": str(sale_fees), "broker_realized_sale_costs": str(realized_fees),
            "costs_above_sale_charges": str(realized_fees - sale_fees)})
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return FeeObservations(checked, account_digest, tuple(trades), sum((Decimal(row["charges"]) for row in trades), Decimal(0)),
                           charges, net, upper, foreign, digest, tuple(reconciliation))


def load_fee_observations(path: Path, account_digest: str, now):
    try:
        return parse_fee_observations(json.loads(path.read_text(encoding="utf-8")), account_digest, now)
    except (OSError, ValueError, TypeError, KeyError):
        return None
