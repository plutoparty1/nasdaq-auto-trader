"""Evidence-bound, user-run repair of settlement valuation errors, never a reset.

Plans preserve original marks and allowed losses. Only proven settlement cash
offsets change valuation. Unmanaged, expired and genuine loss halts stay in place.
"""
from datetime import datetime,timezone
from decimal import Decimal
import hashlib,json,sqlite3
from zoneinfo import ZoneInfo

def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'))
def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()
def stamp(value):
    result=datetime.fromisoformat(value)
    if result.tzinfo is None:raise ValueError('repair_naive_timestamp')
    return result
def number(value):
    if isinstance(value,bool):raise ValueError('repair_number_invalid')
    result=Decimal(str(value))
    if not result.is_finite():raise ValueError('repair_number_invalid')
    return result

def build_repair_plan(connection,account,evidence,transactions,now):
    if evidence['account_digest']!=account or transactions['account_digest']!=account:
        raise ValueError('repair_account_mismatch')
    age=(now-stamp(evidence['checked_at'])).total_seconds()
    if not 0<=age<=180:raise ValueError('repair_evidence_not_fresh')
    connection.row_factory=sqlite3.Row
    def query(sql):return [dict(r) for r in connection.execute(sql,(account,)).fetchall()]
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='valuation_repair_log'").fetchone():
        if connection.execute('SELECT 1 FROM valuation_repair_log WHERE account=?',(account,)).fetchone():
            return {'status':'already_repaired','account':account}
    obs=query('SELECT at,equity,cash FROM observations WHERE account=? ORDER BY at')
    if not obs or number(obs[0]['equity'])!=number(obs[0]['cash']):
        raise ValueError('repair_flat_funded_baseline_required')
    if query('SELECT amount_usd FROM cashflows WHERE account=?'):
        raise ValueError('repair_external_flows_require_separate_reconciliation')
    start=stamp(obs[0]['at']);initial=number(obs[0]['cash'])
    pages=transactions['transactions']
    if pages.get('complete') is not True:raise ValueError('repair_incomplete_transactions')
    rows=[r for p in pages['pages'] for r in p.get('output1',[])]
    orders=[o for o in evidence['orders'] if o['at'] and stamp(o['at'])>=start]
    if not orders:raise ValueError('repair_trade_coverage_missing')
    legs=[];used=set()
    for order in orders:
        day=stamp(order['at']).astimezone(ZoneInfo('America/New_York')).strftime('%Y%m%d')
        side='02' if order['side']=='buy' else '01'
        matches=[r for r in rows if r.get('trad_dt')==day and r.get('pdno')==order['symbol'] and
            r.get('sll_buy_dvsn_cd')==side and r.get('crcy_cd')=='USD' and
            number(r.get('ccld_qty'))==number(order['quantity']) and
            abs(number(r.get('ft_ccld_unpr2',r.get('ovrs_stck_ccld_unpr')))-number(order['price']))<=Decimal('.000001')]
        if len(matches)!=1:raise ValueError('repair_trade_match_ambiguous')
        row=matches[0];key=digest(row)
        if key in used:raise ValueError('repair_trade_reused')
        used.add(key)
        net=number(row['frcr_excc_amt_1'])
        if net<=0:raise ValueError('repair_settlement_amount_invalid')
        legs.append({'at':order['at'],'net':str(-net if side=='02' else net),'settles':row['sttl_dt'],
                     'symbol':order['symbol'],'side':order['side'],'quantity':order['quantity']})
    # Every broker transaction after the baseline must be represented by a fill.
    relevant=[r for r in rows if r.get('trad_dt','')>=start.astimezone(ZoneInfo('America/New_York')).strftime('%Y%m%d')]
    if {digest(r) for r in relevant}!=used:raise ValueError('repair_unmatched_transaction')
    groups={}
    for leg in legs:groups[leg['settles']]=groups.get(leg['settles'],Decimal(0))+number(leg['net'])
    admissible={initial};running=initial
    for day,net in sorted(groups.items()):running+=net;admissible.add(running)
    if any(min(abs(number(o['cash'])-v) for v in admissible)>Decimal('.00001') for o in obs):
        raise ValueError('repair_unexplained_cash_movement')
    raw=evidence['present_balance'];curr=raw['output2']
    if isinstance(curr,dict):curr=[curr]
    usd=[r for r in curr if r.get('crcy_cd')=='USD']
    if len(usd)!=1:raise ValueError('repair_currency_ambiguous')
    row=usd[0]
    from .production_account import usd_settlement_snapshot
    from .models import Position
    usd_settlement_snapshot(raw,{s:Position(s,p['qty'],p['value'],0) for s,p in evidence['positions'].items()},'USD')
    net_cash=number(row['frcr_dncl_amt_2'])-number(row['frcr_buy_amt_smtl'])+number(row['frcr_sll_amt_smtl'])
    if abs(initial+sum((number(l['net']) for l in legs),Decimal(0))-net_cash)>Decimal('.00001'):
        raise ValueError('repair_current_cash_not_reconciled')
    # Current open quantities must reconcile to the complete fill ledger too.
    holdings={}
    for leg in legs:holdings[leg['symbol']]=holdings.get(leg['symbol'],Decimal(0))+number(leg['quantity'])*(1 if leg['side']=='buy' else -1)
    actual={s:number(p['qty']) for s,p in evidence['positions'].items()}
    if {s:q for s,q in holdings.items() if q}!=actual:raise ValueError('repair_holdings_not_reconciled')
    by_at={o['at']:o for o in obs}
    if len(by_at)!=len(obs):raise ValueError('repair_duplicate_observation')
    events=query('SELECT period,at,equity,baseline_at,baseline_equity,allowed_loss FROM loss_evidence WHERE account=? ORDER BY at,period')
    needed={e['at'] for e in events}|{e['baseline_at'] for e in events}
    days=set()
    for o in obs:
        day=stamp(o['at']).astimezone(ZoneInfo('America/New_York')).date()
        if day not in days:needed.add(o['at']);days.add(day)
    def offset(at):
        observed=by_at.get(at)
        if at not in by_at:
            # A period baseline can precede the first trade and need not be an observation.
            if all(stamp(l['at'])>stamp(at) for l in legs):return Decimal(0)
            left=next((o for o in reversed(obs) if stamp(o['at'])<stamp(at)),None)
            right=next((o for o in obs if stamp(o['at'])>stamp(at)),None)
            if right is None and stamp(evidence['checked_at'])>=stamp(at):
                right={'at':evidence['checked_at'],'cash':float(number(row['frcr_dncl_amt_2']))}
            if (left is None or right is None or number(left['cash'])!=number(right['cash'])
                or (stamp(right['at'])-stamp(left['at'])).total_seconds()>180
                or any(stamp(left['at'])<=stamp(l['at'])<=stamp(right['at']) for l in legs)):
                raise ValueError('repair_event_observation_missing')
            observed=left
        if any(abs((stamp(at)-stamp(l['at'])).total_seconds())<30 for l in legs):
            raise ValueError('repair_fill_boundary_ambiguous')
        economic=initial+sum((number(l['net']) for l in legs if stamp(l['at'])<=stamp(at)),Decimal(0))
        return economic-number(observed['cash'])
    changes=[]
    for at in sorted(needed):
        delta=offset(at)
        if delta and at in by_at:
            old=by_at[at]
            changes.append({**old,'new_equity':float(number(old['equity'])+delta)})
    corrected=[]
    for e in events:
        corrected.append({**e,'new_equity':float(number(e['equity'])+offset(e['at'])),
            'new_baseline_equity':float(number(e['baseline_equity'])+offset(e['baseline_at']))})
    managed={r['period'] for r in query('SELECT period FROM managed_loss_halts WHERE account=?')}
    halts={r['period'] for r in query('SELECT period FROM halts WHERE account=?')}
    periods={r['id']:r for r in query('SELECT id,started,expires FROM periods WHERE account=?')}
    remove=[]
    for key in sorted(managed&halts):
        scoped=[e for e in corrected if e['period']==key]
        if key.startswith('period:'):
            p=periods.get(key[7:])
            if p is None or now>=stamp(p['expires']):continue
        elif key=='period':continue
        if scoped and all(number(e['new_equity'])>number(e['new_baseline_equity'])-number(e['allowed_loss']) for e in scoped):
            remove.append(key)
    plan={'status':'prepared','account':account,'created_at':now.isoformat(),'source_evidence':digest(evidence),
          'transactions_digest':digest(transactions),'cash_reconciled_usd':str(net_cash),
          'observation_changes':changes,'loss_event_changes':corrected,'remove_proven_false_managed_halts':remove,
          'preserve_halts':sorted(halts-set(remove)),'policy':'No external flows inferred; marks, fees, limits, attempt counts and period expiry preserved.'}
    plan['digest']=digest(plan)
    return plan

def apply_repair_plan(connection,plan,now):
    if plan['status']=='already_repaired':return 'already_repaired'
    unsigned={k:v for k,v in plan.items() if k!='digest'}
    if digest(unsigned)!=plan['digest']:raise ValueError('repair_plan_modified')
    if not 0<=(now-stamp(plan['created_at'])).total_seconds()<=180:raise ValueError('repair_plan_expired')
    account=plan['account']
    connection.execute('BEGIN IMMEDIATE')
    try:
        count=connection.execute('SELECT COUNT(*) FROM loss_evidence WHERE account=?',(account,)).fetchone()[0]
        halts={r[0] for r in connection.execute('SELECT period FROM halts WHERE account=?',(account,))}
        if count!=len(plan['loss_event_changes']) or halts!=set(plan['preserve_halts'])|set(plan['remove_proven_false_managed_halts']):
            raise ValueError('repair_loss_state_changed')
        connection.execute('CREATE TABLE IF NOT EXISTS valuation_repair_log(account TEXT,digest TEXT PRIMARY KEY,applied_at TEXT,payload TEXT)')
        if connection.execute('SELECT 1 FROM valuation_repair_log WHERE account=?',(account,)).fetchone():
            raise ValueError('repair_already_applied')
        for o in plan['observation_changes']:
            count=connection.execute('UPDATE observations SET equity=? WHERE account=? AND at=? AND equity=? AND cash=?',
                (o['new_equity'],account,o['at'],o['equity'],o['cash'])).rowcount
            if count!=1:raise ValueError('repair_observation_changed')
        for e in plan['loss_event_changes']:
            count=connection.execute('UPDATE loss_evidence SET equity=?,baseline_equity=? WHERE account=? AND period=? AND at=? AND equity=? AND baseline_equity=? AND allowed_loss=?',
                (e['new_equity'],e['new_baseline_equity'],account,e['period'],e['at'],e['equity'],e['baseline_equity'],e['allowed_loss'])).rowcount
            if count!=1:raise ValueError('repair_loss_event_changed')
        for key in plan['remove_proven_false_managed_halts']:
            if not connection.execute('SELECT 1 FROM managed_loss_halts WHERE account=? AND period=?',(account,key)).fetchone():
                raise ValueError('repair_unmanaged_halt_changed')
            connection.execute('DELETE FROM halts WHERE account=? AND period=?',(account,key))
            connection.execute('INSERT INTO loss_corrections VALUES (?,?,?,?)',(account,key,now.isoformat(),plan['digest']))
        connection.execute('INSERT INTO valuation_repair_log VALUES (?,?,?,?)',(account,plan['digest'],now.isoformat(),canonical(plan)))
        connection.commit()
    except BaseException:
        connection.rollback();raise
    return 'repaired'
