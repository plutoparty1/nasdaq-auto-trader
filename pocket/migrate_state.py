"""Refresh safety ledgers once, after the old server stops; copy no authority."""
from __future__ import annotations
from contextlib import contextmanager
from datetime import UTC,datetime,timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3


@contextmanager
def locked(path):
    with path.open('a+b') as stream:
        if stream.seek(0,2)==0:stream.write(b'0');stream.flush()
        stream.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def migrate(home):
    config=json.loads((home/'server-settings.json').read_text(encoding='utf-8'))
    profile=(home/config['production_dir']).resolve()
    if not profile.is_relative_to((home/'.pocket-state').resolve()):raise RuntimeError('migration_profile_outside_state')
    old=home/'.pocket-state/production/operating_state/NasdaqAutoTrader'
    new=profile/'operating_state/NasdaqAutoTrader'
    marker=profile/'migration-activated.json'
    with locked(profile/'activation.lock'):
        if marker.exists():return {'status':'already_migrated','orders_submitted':False}
        runtime=new/'runtime'
        if any((runtime/name).exists() for name in ('production-approval.json','trading_session.live-authorization.json')):
            raise RuntimeError('new_runtime_already_authorized')
        consent=new/'pocket_web/recurring-consent.json'
        if consent.exists() and json.loads(consent.read_text(encoding='utf-8')).get('enabled'):
            raise RuntimeError('new_runtime_consent_present')
        target=new/'pocket_web/live-account.sqlite3';source=old/'pocket_web/live-account.sqlite3'
        if not source.is_file() or not target.is_file():raise RuntimeError('migration_ledger_missing')
        dest=sqlite3.connect(target);src=sqlite3.connect(source)
        try:
            periods=dest.execute('SELECT account,id,started,expires,equity FROM periods').fetchall()
            # A pre-activation web session may already contain reviewed funding or
            # new loss evidence. Never discard it in a whole-database backup.
            for table in ('cashflows','loss_evidence','loss_corrections','managed_loss_halts'):
                exists=dest.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone()
                if exists and dest.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():
                    raise RuntimeError('new_runtime_accounting_activity_present')
            for table in ('buy_attempts','buy_attempts_v2'):
                exists=dest.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone()
                if exists:
                    src_exists=src.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone()
                    source_rows=set(src.execute('SELECT * FROM '+table).fetchall()) if src_exists else set()
                    if not set(dest.execute('SELECT * FROM '+table).fetchall())<=source_rows:
                        raise RuntimeError('new_runtime_risk_activity_present')
            backup=sqlite3.connect(target.with_name('live-account.pre-activation.sqlite3'))
            try:dest.backup(backup)
            finally:backup.close()
            src.backup(dest)
            with dest:
                dest.execute('CREATE TABLE IF NOT EXISTS periods(account TEXT,id TEXT,started TEXT,expires TEXT,equity REAL,PRIMARY KEY(account,id))')
                dest.executemany('INSERT OR IGNORE INTO periods VALUES (?,?,?,?,?)',periods)
                snapshot=profile/'migration-source-period.json'
                value=json.loads(snapshot.read_text(encoding='utf-8-sig')) if snapshot.exists() else {}
                if value.get('enabled') and value.get('consent_id'):
                    start=datetime.fromisoformat(value['started_at']);end=datetime.fromisoformat(value['expires_at'])
                    if not start.tzinfo or not end.tzinfo or not timedelta(0)<end-start<=timedelta(days=30):raise RuntimeError('migration_period_invalid')
                    for (account,) in dest.execute('SELECT DISTINCT account FROM observations').fetchall():
                        row=dest.execute('SELECT equity FROM observations WHERE account=? AND at<=? ORDER BY at DESC LIMIT 1',(account,start.isoformat())).fetchone()
                        row=row or dest.execute('SELECT equity FROM observations WHERE account=? ORDER BY at LIMIT 1',(account,)).fetchone()
                        if row:dest.execute('INSERT OR IGNORE INTO periods VALUES (?,?,?,?,?)',(account,value['consent_id'],start.isoformat(),end.isoformat(),row[0]))
                for account,identity in dest.execute('SELECT account,id FROM periods').fetchall():
                    dest.execute('INSERT OR IGNORE INTO halts SELECT account,? FROM halts WHERE account=? AND period=?',('period:'+identity,account,'period'))
        finally:src.close();dest.close()
        runtime.mkdir(parents=True,exist_ok=True)
        for name in ('trading_session.json','managed_buy_receipts.json','production_daily_baseline.json'):
            if (old/'runtime'/name).is_file():shutil.copy2(old/'runtime'/name,runtime/name)
        if (old/'pocket_web/settings.json').is_file():shutil.copy2(old/'pocket_web/settings.json',new/'pocket_web/settings.json')
        result={'status':'migrated','at':datetime.now(UTC).isoformat(),'risk_history_refreshed':True,
            'authorization_copied':False,'orders_submitted':False}
        temp=marker.with_suffix('.tmp');temp.write_text(json.dumps(result,indent=2),encoding='utf-8');temp.replace(marker)
        return result


if __name__=='__main__':print(json.dumps(migrate(Path(__file__).resolve().parent)))
