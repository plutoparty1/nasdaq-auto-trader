"""USD cash plus validated held value; a purchase is not an equity loss."""
from __future__ import annotations
from decimal import Decimal, InvalidOperation
from math import isfinite
from .brokers.common import BrokerRequestError
from .brokers.kis_client import KISClient
from .models import AccountSnapshot, Position


def usd_account_snapshot(cash: AccountSnapshot, positions: dict[str, Position], currency: str) -> AccountSnapshot:
    if currency.upper() != 'USD':
        raise BrokerRequestError('production_usd_account_currency_required')
    if (not all(isfinite(v) and v>=0 for v in (cash.cash,cash.buying_power))
        or any(not isfinite(p.market_value) or p.market_value<=0 or not isfinite(p.qty) or p.qty<=0 for p in positions.values())):
        raise BrokerRequestError('production_equity_valuation_unavailable')
    equity=cash.cash+sum(p.market_value for p in positions.values())
    if not isfinite(equity):
        raise BrokerRequestError('production_equity_valuation_unavailable')
    return AccountSnapshot(cash.cash,equity,cash.buying_power)


class ProductionUSDClient(KISClient):
    def get_account(self,refresh=False):
        account,self.last_equity_evidence=usd_settlement_snapshot(
            self._inquire_present_balance(refresh=refresh),self.list_positions(refresh=refresh),self.credentials.currency)
        return account


def usd_settlement_snapshot(payload, positions, currency):
    """Value executed trades, while never spending unsettled sale receivables.

    KIS output2 supplies currency-specific settlement debits/credits. The
    aggregate output3 unsettled totals are in KRW and must not be added to USD.
    """
    if currency.upper()!='USD':
        raise BrokerRequestError('production_usd_account_currency_required')
    rows=payload.get('output2')
    if isinstance(rows,dict):rows=[rows]
    if not isinstance(rows,list):
        raise BrokerRequestError('production_settlement_fields_unavailable')
    usd=[r for r in rows if isinstance(r,dict) and r.get('crcy_cd')=='USD']
    if len(usd)!=1:
        raise BrokerRequestError('production_settlement_currency_unavailable')
    def amount(row,key):
        try:
            value=row[key]
            if isinstance(value,bool) or value is None or value=='':raise ValueError()
            result=Decimal(str(value))
            if not result.is_finite() or result<0:raise ValueError()
            return result
        except (KeyError,ValueError,InvalidOperation,TypeError):
            raise BrokerRequestError('production_settlement_fields_unavailable') from None
    row=usd[0]
    settled,buy_debits,sale_credits=(amount(row,key) for key in
        ('frcr_dncl_amt_2','frcr_buy_amt_smtl','frcr_sll_amt_smtl'))
    totals=payload.get('output3',{})
    if isinstance(totals,list) and len(totals)==1:totals=totals[0]
    if not isinstance(totals,dict):
        raise BrokerRequestError('production_settlement_fields_unavailable')
    if amount(totals,'tot_loan_amt')!=0:
        raise BrokerRequestError('production_account_loan_review_required')
    cash_available=max(Decimal(0),settled-buy_debits)
    # Validation of every holding remains shared with the ordinary USD snapshot.
    held=usd_account_snapshot(AccountSnapshot(0,0,0),positions,currency).equity
    equity=settled-buy_debits+sale_credits+Decimal(str(held))
    if not equity.is_finite() or equity<cash_available:
        raise BrokerRequestError('production_equity_valuation_unavailable')
    if not all(isfinite(float(v)) for v in (cash_available,equity)):
        raise BrokerRequestError('production_equity_valuation_unavailable')
    account=AccountSnapshot(float(cash_available),float(equity),float(cash_available))
    detail={'basis':'USD settlement cash - unsettled purchase debits + unsettled sale credits + holdings',
        'settled_cash_usd':str(settled),'unsettled_buy_debits_usd':str(buy_debits),
        'unsettled_sale_credits_usd':str(sale_credits),'spendable_cash_ceiling_usd':str(cash_available),
        'held_value_usd':str(held),'equity_usd':str(equity),
        'unsettled_sale_credits_spendable':False}
    return account,detail
