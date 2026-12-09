from copy import deepcopy
from datetime import datetime,timezone,timedelta
import json,sqlite3
import pytest
from nasdaq_auto_trader.models import AccountSnapshot
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.valuation_repair import build_repair_plan,apply_repair_plan,digest

NOW=datetime(2026,10,24,1,tzinfo=timezone.utc)
T=lambda s:datetime.fromisoformat(s)

def fixture(tmp_path,genuine=False):
    store=PocketStore(tmp_path)
    store.period_id='p'
    start='2026-10-18T00:13:00+00:00'
    store.begin_period('a',{'period_id':'p','consent_id':'p','started_at':start,'expires_at':'2026-11-17T00:13:00+00:00'},62.8)
    for at,eq,cash in [(start,62.8,62.8),('2026-10-22T04:00:00+00:00',73.28,55.21),
        ('2026-10-22T23:20:00+00:00',63.15,44.82),('2026-10-23T04:00:00+00:00',63.15,44.82),
        ('2026-10-23T13:41:00+00:00',48 if genuine else 55.2,44.82)]:
        store.observe('a',AccountSnapshot(cash,eq,cash),T(at))
        store.loss_block('a',eq,60.5,T(at))
    with store.db() as db:db.execute('INSERT INTO halts VALUES (?,?)',('a','legacy'))
    rows=[('APAC','buy',10.3,'2026-10-20T14:24:44+00:00','20261021','10.32'),
          ('WHF','buy',7.5,'2026-10-20T16:27:02+00:00','20261021','7.51'),
          ('APAC','sell',10.27,'2026-10-20T16:27:41+00:00','20261021','10.24'),
          ('AXIN','buy',10.37,'2026-10-21T13:31:36+00:00','20261022','10.39'),
          ('WHF','sell',7.91,'2026-10-23T13:40:14+00:00','20261026','7.89')]
    evidence={'account_digest':'a','checked_at':NOW.isoformat(),
        'orders':[{'symbol':s,'side':side,'price':p,'quantity':1,'at':at} for s,side,p,at,day,net in rows],
        'present_balance':{'output2':[{'crcy_cd':'USD','frcr_dncl_amt_2':'44.82','frcr_buy_amt_smtl':'0','frcr_sll_amt_smtl':'7.89'}],'output3':{'tot_loan_amt':'0'}},
        'positions':{'AXIN':{'qty':1,'value':10.38}}}
    transactions={'account_digest':'a','transactions':{'complete':True,'pages':[{'output1':[
        {'pdno':s,'sll_buy_dvsn_cd':'02' if side=='buy' else '01','trad_dt':T(at).strftime('%Y%m%d'),
         'sttl_dt':day,'ccld_qty':'1','ft_ccld_unpr2':str(p),'frcr_excc_amt_1':net,'crcy_cd':'USD'}
        for s,side,p,at,day,net in rows]}]}}
    return store,evidence,transactions

def plan(store,evidence,transactions):
    with sqlite3.connect(store.path) as c:return build_repair_plan(c,'a',evidence,transactions,NOW)

def test_only_proven_false_managed_halts_are_repaired_and_originals_audited(tmp_path):
    store,e,t=fixture(tmp_path);p=plan(store,e,t)
    assert set(p['remove_proven_false_managed_halts'])=={'2026-10-22','2026-10-23','period:p'}
    assert p['preserve_halts']==['legacy']
    assert p['cash_reconciled_usd']=='52.71'
    with sqlite3.connect(store.path) as c:
        assert apply_repair_plan(c,p,NOW)=='repaired'
        assert c.execute('SELECT period FROM halts').fetchall()==[('legacy',)]
        audited=json.loads(c.execute('SELECT payload FROM valuation_repair_log').fetchone()[0])
        assert audited['loss_event_changes'][0]['baseline_equity']==73.28
    assert store.loss_block('a',63.09,None,NOW)==''
    assert plan(store,e,t)['status']=='already_repaired'

def test_real_market_loss_and_unmanaged_halts_survive_even_if_current_value_recovers(tmp_path):
    store,e,t=fixture(tmp_path,genuine=True);p=plan(store,e,t)
    assert p['remove_proven_false_managed_halts']==['2026-10-22']
    assert set(p['preserve_halts'])=={'legacy','2026-10-23','period:p'}
    with sqlite3.connect(store.path) as c:apply_repair_plan(c,p,NOW)
    assert store.loss_block('a',63.09,None,NOW)=='pocket_loss_or_period_limit'

@pytest.mark.parametrize('fault',['stale','wrong_account','unknown_cash','wrong_holdings','missing_trade','missing_cash','flows','duplicate_leg'])
def test_unproven_cash_history_or_broker_data_cannot_unlock_halts(tmp_path,fault):
    store,e,t=fixture(tmp_path)
    if fault=='stale':e['checked_at']=(NOW-timedelta(seconds=181)).isoformat()
    if fault=='wrong_account':e['account_digest']='other'
    if fault=='unknown_cash':
        with store.db() as c:c.execute('UPDATE observations SET cash=45 WHERE at=?',('2026-10-23T13:41:00+00:00',))
    if fault=='wrong_holdings':e['positions']['AXIN']['qty']=2
    if fault=='missing_trade':t['transactions']['pages'][0]['output1'].pop()
    if fault=='missing_cash':e['present_balance']['output2'][0]['frcr_sll_amt_smtl']='0'
    if fault=='flows':
        with store.db() as c:c.execute('INSERT INTO cashflows VALUES (?,?,?,?,?,?,?,?)',('a','flow',NOW.isoformat(),'1','deposit','digest','source',NOW.isoformat()))
    if fault=='duplicate_leg':e['orders'].append(deepcopy(e['orders'][0]))
    with pytest.raises(ValueError):plan(store,e,t)
    with store.db() as c:assert c.execute('SELECT COUNT(*) FROM halts').fetchone()[0]==4

def test_new_loss_event_after_preparation_prevents_entire_repair(tmp_path):
    store,e,t=fixture(tmp_path);p=plan(store,e,t)
    with store.db() as c:c.execute('INSERT INTO loss_evidence VALUES (?,?,?,?,?,?,?)',('a','period:p',NOW.isoformat(),1,'2026-10-18T00:13:00+00:00',62.8,3.63))
    with sqlite3.connect(store.path) as c:
        with pytest.raises(ValueError,match='repair_loss_state_changed'):apply_repair_plan(c,p,NOW)
        assert c.execute('SELECT equity FROM observations WHERE at=?',('2026-10-22T04:00:00+00:00',)).fetchone()[0]==73.28

def test_tampered_or_expired_plan_cannot_modify_database(tmp_path):
    store,e,t=fixture(tmp_path);p=plan(store,e,t)
    p['remove_proven_false_managed_halts'].append('legacy')
    with sqlite3.connect(store.path) as c:
        with pytest.raises(ValueError,match='repair_plan_modified'):apply_repair_plan(c,p,NOW)
    p=plan(store,e,t)
    with sqlite3.connect(store.path) as c:
        with pytest.raises(ValueError,match='repair_plan_expired'):apply_repair_plan(c,p,NOW+timedelta(seconds=181))

def test_expired_period_cannot_be_unlocked_by_a_valuation_repair(tmp_path):
    store,e,t=fixture(tmp_path)
    with store.db() as c:c.execute('UPDATE periods SET expires=?',((NOW-timedelta(days=1)).isoformat(),))
    p=plan(store,e,t)
    assert 'period:p' in p['preserve_halts']
