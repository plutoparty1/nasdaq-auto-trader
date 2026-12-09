from copy import deepcopy
from decimal import Decimal
import pytest
from nasdaq_auto_trader.models import AccountSnapshot,Position
from nasdaq_auto_trader.production_account import usd_settlement_snapshot
from nasdaq_auto_trader.brokers.common import BrokerRequestError

def payload(cash='44.82',buys='0',sales='7.89'):
    return {'output2':[{'crcy_cd':'USD','frcr_dncl_amt_2':cash,'frcr_buy_amt_smtl':buys,'frcr_sll_amt_smtl':sales}],
            'output3':{'tot_loan_amt':'0','ustl_sll_amt_smtl':'10451'}}

def test_actual_whf_sale_is_receivable_not_account_loss_or_spendable_cash():
    account,evidence=usd_settlement_snapshot(payload(),{'AXIN':Position('AXIN',1,10.38,10.37)},'USD')
    assert account==AccountSnapshot(44.82,63.09,44.82)
    assert evidence['unsettled_sale_credits_usd']=='7.89'
    assert not evidence['unsettled_sale_credits_spendable']

def test_unsettled_buy_is_not_counted_twice():
    account,_=usd_settlement_snapshot(payload(cash='55.21',buys='10.39',sales='0'),
        {'AXIN':Position('AXIN',1,10.38,10.37),'WHF':Position('WHF',1,7.95,7.5)},'USD')
    assert account==AccountSnapshot(44.82,63.15,44.82)

def test_settlement_posting_is_equity_neutral_in_both_directions():
    positions={'AXIN':Position('AXIN',1,10.38,10.37)}
    before,_=usd_settlement_snapshot(payload(),positions,'USD')
    after,_=usd_settlement_snapshot(payload(cash='52.71',sales='0'),positions,'USD')
    assert before.equity==after.equity and before.cash<after.cash
    a,_=usd_settlement_snapshot(payload(cash='55.21',buys='10.39',sales='0'),positions,'USD')
    b,_=usd_settlement_snapshot(payload(cash='44.82',sales='0'),positions,'USD')
    assert a==b

@pytest.mark.parametrize('field',['frcr_dncl_amt_2','frcr_buy_amt_smtl','frcr_sll_amt_smtl'])
@pytest.mark.parametrize('bad',[None,'',True,'NaN','Infinity','-1'])
def test_missing_or_invalid_settlement_fields_never_mean_zero(field,bad):
    data=payload();data['output2'][0][field]=bad
    with pytest.raises(BrokerRequestError):usd_settlement_snapshot(data,{},'USD')

def test_duplicate_currency_or_loan_is_not_silently_accepted():
    data=payload();data['output2']*=2
    with pytest.raises(BrokerRequestError):usd_settlement_snapshot(data,{},'USD')
    data=payload();data['output3']['tot_loan_amt']='1'
    with pytest.raises(BrokerRequestError):usd_settlement_snapshot(data,{},'USD')

def test_other_currency_totals_never_enter_usd_equity():
    data=payload();data['output2'].insert(0,{'crcy_cd':'JPY','frcr_dncl_amt_2':'999999','frcr_buy_amt_smtl':'0','frcr_sll_amt_smtl':'999999'})
    account,_=usd_settlement_snapshot(data,{},'USD')
    assert account.cash==44.82 and account.equity==52.71

@pytest.mark.parametrize('field',['frcr_buy_amt_smtl','frcr_sll_amt_smtl'])
def test_absent_fields_fail_closed_instead_of_creating_fake_drawdown(field):
    data=payload();del data['output2'][0][field]
    with pytest.raises(BrokerRequestError):usd_settlement_snapshot(data,{},'USD')
