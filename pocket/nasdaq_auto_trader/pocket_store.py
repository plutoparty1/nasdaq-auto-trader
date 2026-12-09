"""Local settings and real account observations; no synthetic balances or fills."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from .pocket_policy import PocketSettings


class PocketStore:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "live-account.sqlite3"
        self.settings_path = root / "settings.json"
        self.period_id = None
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS observations (account TEXT, at TEXT, equity REAL, cash REAL);
                CREATE TABLE IF NOT EXISTS buy_attempts (account TEXT, day TEXT, symbol TEXT, at TEXT,
                    UNIQUE(account, day, symbol));
                CREATE TABLE IF NOT EXISTS halts (account TEXT, period TEXT, PRIMARY KEY(account,period));
                CREATE TABLE IF NOT EXISTS periods(account TEXT, id TEXT, started TEXT, expires TEXT, equity REAL, PRIMARY KEY(account,id));
                CREATE TABLE IF NOT EXISTS buy_attempts_v2(account TEXT, day TEXT, intent TEXT, symbol TEXT, at TEXT, PRIMARY KEY(account,day,intent));
                CREATE TABLE IF NOT EXISTS cashflows(account TEXT, reference TEXT, occurred_at TEXT,
                    amount_usd TEXT, kind TEXT, source_sha256 TEXT, source_label TEXT, imported_at TEXT,
                    PRIMARY KEY(account,reference));
                CREATE TABLE IF NOT EXISTS managed_loss_halts(account TEXT, period TEXT, PRIMARY KEY(account,period));
                CREATE TABLE IF NOT EXISTS loss_evidence(account TEXT, period TEXT, at TEXT,
                    equity REAL, baseline_at TEXT, baseline_equity REAL, allowed_loss REAL,
                    PRIMARY KEY(account,period,at));
                CREATE TABLE IF NOT EXISTS loss_corrections(account TEXT, period TEXT, at TEXT, source_sha256 TEXT);
                CREATE INDEX IF NOT EXISTS observations_account_at ON observations(account,at);
                CREATE INDEX IF NOT EXISTS cashflows_account_at ON cashflows(account,occurred_at);
            """)

    @contextmanager
    def db(self):
        connection=sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def settings(self):
        if not self.settings_path.exists():
            return PocketSettings()
        return PocketSettings.parse(json.loads(self.settings_path.read_text(encoding="utf-8")))

    def save_settings(self, settings):
        temporary = self.settings_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(settings), ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temporary.replace(self.settings_path)

    def observe(self, account, snapshot, now):
        with self.db() as db:
            row = db.execute("SELECT at FROM observations WHERE account=? ORDER BY at DESC LIMIT 1", (account,)).fetchone()
            if row is None or row[0][:16] != now.isoformat()[:16]:
                db.execute("INSERT INTO observations VALUES (?,?,?,?)", (account, now.isoformat(), snapshot.equity, snapshot.cash))

    def history(self, account):
        with self.db() as db:
            rows = db.execute("SELECT at,equity,cash FROM observations WHERE account=? ORDER BY at", (account,)).fetchall()
        return [{"at": row[0], "equity": row[1], "cash": row[2]} for row in rows]

    def claim_buy(self, account, day, symbol, now, intent=None, max_attempts=2):
        # Reserve attempts before submission. Unknown/rejected outcomes consume a slot.
        if type(max_attempts) is not int or not 1<=max_attempts<=6:
            raise ValueError('buy_attempt_limit_invalid')
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT COUNT(*) FROM buy_attempts WHERE account=? AND day=?", (account,day)).fetchone()[0]
            count += db.execute("SELECT COUNT(*) FROM buy_attempts_v2 WHERE account=? AND day=?", (account,day)).fetchone()[0]
            if count >= max_attempts:
                return False
            try:
                if intent:
                    db.execute("INSERT INTO buy_attempts_v2 VALUES (?,?,?,?,?)", (account,day,intent,symbol,now.isoformat()))
                else:
                    db.execute("INSERT INTO buy_attempts VALUES (?,?,?,?)", (account, day, symbol, now.isoformat()))
            except sqlite3.IntegrityError:
                return False
        return True

    def loss_block(self, account, equity, budget_usd, now):
        from zoneinfo import ZoneInfo
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        history = self.history(account)
        if not history:
            return "account_baseline_required"
        first = history[0]
        period_key = "period"
        if self.period_id:
            with self.db() as db:
                period = db.execute("SELECT started,expires,equity FROM periods WHERE account=? AND id=?",(account,self.period_id)).fetchone()
            if period is None:return "account_baseline_required"
            if now >= datetime.fromisoformat(period[1]):return "pocket_period_expired"
            first = {"at":period[0], "equity":period[2]}
            period_key = "period:"+self.period_id
        today = [r for r in history if datetime.fromisoformat(r["at"]).astimezone(ZoneInfo("America/New_York")).date().isoformat() == day]
        daily_start = today[0] if today else history[-1]
        daily_baseline = daily_start["equity"]
        daily_equity = equity - self.external_flows(account, datetime.fromisoformat(daily_start['at']), now)
        period_equity = equity - self.external_flows(account, datetime.fromisoformat(first['at']), now)
        age = (now - datetime.fromisoformat(first["at"])).total_seconds() / 86400
        with self.db() as db:
            # Cash mode freezes each loss denominator at its own equity baseline.
            # A later deposit cannot enlarge an existing loss allowance or clear a halt.
            daily_limit = (daily_baseline if budget_usd is None else budget_usd) * .02
            period_limit = (first["equity"] if budget_usd is None else budget_usd) * .06
            if daily_equity <= daily_baseline-daily_limit:
                self._record_loss(db,account,day,equity,daily_start,daily_limit,now)
            if period_equity <= first["equity"]-period_limit:
                self._record_loss(db,account,period_key,equity,first,period_limit,now)
            if age >= 30:
                # Expiration is not a cash-flow-adjustable loss.
                db.execute('DELETE FROM managed_loss_halts WHERE account=? AND period=?',(account,period_key))
                db.execute("INSERT OR IGNORE INTO halts VALUES (?,?)",(account,period_key))
            halted = db.execute("SELECT period FROM halts WHERE account=? AND period IN (?, ?)", (account,day,period_key)).fetchall()
        return "pocket_loss_or_period_limit" if halted else ""

    def import_cashflows(self, account, text, source_label, reviewed, now):
        from .pocket_cashflows import parse_cashflows
        from decimal import Decimal
        if not account or reviewed is not True or not isinstance(source_label,str) or not 3<=len(source_label.strip())<=200:
            raise ValueError('cashflow_review_and_source_required')
        rows,digest=parse_cashflows(text,now)
        added=0
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in rows:
                previous=db.execute('SELECT occurred_at,amount_usd,kind FROM cashflows WHERE account=? AND reference=?',(account,row.reference)).fetchone()
                if previous:
                    if (previous[0]!=row.occurred_at or Decimal(previous[1])!=Decimal(row.amount_usd) or previous[2]!=row.kind):
                        raise ValueError('cashflow_reference_conflict')
                    continue
                db.execute('INSERT INTO cashflows VALUES (?,?,?,?,?,?,?,?)',
                    (account,row.reference,row.occurred_at,row.amount_usd,row.kind,digest,source_label.strip(),now.isoformat()))
                added+=1
            corrected=self._correct_flow_halts(db,account,digest,now)
        return {'imported':added,'already_recorded':len(rows)-added,'source_sha256':digest,
            'corrected_false_loss_halts':corrected,'scope':'user-reviewed external USD flows only; genuine and legacy halts retained'}

    def _record_loss(self,db,account,period,equity,baseline,allowed,now):
        existing=db.execute('SELECT 1 FROM halts WHERE account=? AND period=?',(account,period)).fetchone()
        if not existing:
            db.execute('INSERT OR IGNORE INTO managed_loss_halts VALUES (?,?)',(account,period))
        managed=db.execute('SELECT 1 FROM managed_loss_halts WHERE account=? AND period=?',(account,period)).fetchone()
        if managed:
            db.execute('INSERT OR IGNORE INTO loss_evidence VALUES (?,?,?,?,?,?,?)',
                (account,period,now.isoformat(),equity,baseline['at'],baseline['equity'],allowed))
        db.execute('INSERT OR IGNORE INTO halts VALUES (?,?)',(account,period))

    def _correct_flow_halts(self,db,account,digest,now):
        from decimal import Decimal
        flows=db.execute('SELECT occurred_at,amount_usd FROM cashflows WHERE account=?',(account,)).fetchall()
        keys=db.execute('SELECT period FROM managed_loss_halts WHERE account=?',(account,)).fetchall()
        corrected=[]
        for (period,) in keys:
            events=db.execute('SELECT at,equity,baseline_at,baseline_equity,allowed_loss FROM loss_evidence WHERE account=? AND period=?',(account,period)).fetchall()
            def breached(event):
                at,equity,start,baseline,allowed=event
                net=float(sum((Decimal(amount) for stamp,amount in flows
                    if datetime.fromisoformat(start)<datetime.fromisoformat(stamp)<=datetime.fromisoformat(at)),Decimal(0)))
                return equity-net<=baseline-allowed
            if events and any(breached(event) for event in events):
                db.execute('INSERT OR IGNORE INTO halts VALUES (?,?)',(account,period))
            elif events:
                changed=db.execute('DELETE FROM halts WHERE account=? AND period=?',(account,period)).rowcount
                if changed:
                    db.execute('INSERT INTO loss_corrections VALUES (?,?,?,?)',(account,period,now.isoformat(),digest))
                    corrected.append(period)
        return corrected

    def external_flows(self, account, start, end):
        from decimal import Decimal
        with self.db() as db:
            rows=db.execute('SELECT occurred_at,amount_usd FROM cashflows WHERE account=?',(account,)).fetchall()
        return float(sum((Decimal(amount) for at,amount in rows if start<datetime.fromisoformat(at)<=end),Decimal(0)))

    def cashflow_performance(self, account, equity, now):
        rows=self.history(account)
        if not rows:return None
        baseline=rows[0]
        external=self.external_flows(account,datetime.fromisoformat(baseline['at']),now)
        with self.db() as db:count=db.execute('SELECT COUNT(*) FROM cashflows WHERE account=?',(account,)).fetchone()[0]
        return {'baseline_at':baseline['at'],'registered_net_flows_usd':external,
            'adjusted_equity_change_usd':equity-baseline['equity']-external,'records':count,
            'scope':'account equity change minus registered external flows; incomplete exports and other trading remain included'}

    def begin_period(self, account, consent, equity):
        from math import isfinite
        from datetime import timedelta
        start,end=datetime.fromisoformat(consent['started_at']),datetime.fromisoformat(consent['expires_at'])
        if not start.tzinfo or not end.tzinfo or not timedelta(0)<end-start<=timedelta(days=30) or not isfinite(equity) or equity<=0:
            raise ValueError('period_baseline_invalid')
        period_id=consent.get('period_id') or consent['consent_id']
        with self.db() as db:
            prior=db.execute('SELECT started,expires FROM periods WHERE account=? AND id=?',(account,period_id)).fetchone()
            if prior:
                if start < datetime.fromisoformat(prior[0]) or end > datetime.fromisoformat(prior[1]):
                    raise ValueError('period_cannot_be_extended_by_rearming')
            else:
                db.execute("INSERT INTO periods VALUES (?,?,?,?,?)",(account,period_id,start.isoformat(),end.isoformat(),equity))
        self.period_id=period_id

    def active_period(self, account, now):
        with self.db() as db:
            rows=db.execute('SELECT id,started,expires,equity FROM periods WHERE account=? ORDER BY started DESC',(account,)).fetchall()
        for identity,start,end,equity in rows:
            if datetime.fromisoformat(start)<=now<datetime.fromisoformat(end):
                return {'id':identity,'started_at':start,'expires_at':end,'equity':equity}
        return None

    def latest_started_period(self, account, now):
        """Find the account's last real period, even after consent expiration."""
        with self.db() as db:
            rows=db.execute("SELECT id,started,expires,equity FROM periods WHERE account=?",(account,)).fetchall()
        eligible=[row for row in rows if datetime.fromisoformat(row[1])<=now]
        if not eligible:return None
        identity,start,end,equity=max(eligible,key=lambda row:datetime.fromisoformat(row[1]))
        return {'id':identity,'started_at':start,'expires_at':end,'equity':equity}
