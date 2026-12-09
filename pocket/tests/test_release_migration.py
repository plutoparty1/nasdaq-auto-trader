import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from migrate_state import migrate


class MigrationChecks(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)
        self.old=self.home/'.pocket-state/production/operating_state/NasdaqAutoTrader'
        self.new=self.home/'.pocket-state/new/operating_state/NasdaqAutoTrader'
        for root in (self.old,self.new):
            (root/'pocket_web').mkdir(parents=True);(root/'runtime').mkdir()
            db=sqlite3.connect(root/'pocket_web/live-account.sqlite3')
            with db:
                db.executescript('CREATE TABLE observations(account TEXT,at TEXT,equity REAL,cash REAL);CREATE TABLE buy_attempts(account TEXT,day TEXT,symbol TEXT,at TEXT);CREATE TABLE halts(account TEXT,period TEXT);CREATE TABLE periods(account TEXT,id TEXT,started TEXT,expires TEXT,equity REAL,PRIMARY KEY(account,id));')
                db.execute('INSERT INTO observations VALUES (?,?,?,?)',('a','2026-10-18T00:00:00+00:00',60,60))
            db.close()
        (self.home/'server-settings.json').write_text(json.dumps({'production_dir':'.pocket-state/new'}))
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        with db:db.execute('INSERT INTO periods VALUES (?,?,?,?,?)',('a','p1','2026-10-18T00:00:00+00:00','2026-11-17T00:00:00+00:00',60))
        db.close()

    def test_latest_attempts_halts_unknowns_and_period_survive(self):
        db=sqlite3.connect(self.old/'pocket_web/live-account.sqlite3')
        with db:
            db.execute('INSERT INTO buy_attempts VALUES (?,?,?,?)',('a','2026-10-18','T','now'))
            db.execute('INSERT INTO halts VALUES (?,?)',('a','period'))
        db.close()
        (self.old/'runtime/trading_session.json').write_text('{"claim":"UNKNOWN"}')
        (self.old/'runtime/production_daily_baseline.json').write_text('{"equity":60}')
        (self.old/'runtime/production-approval.json').write_text('OLD AUTHORITY')
        self.assertEqual(migrate(self.home)['status'],'migrated')
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        try:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM buy_attempts').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT equity FROM periods WHERE id=?',('p1',)).fetchone()[0],60)
            self.assertTrue(db.execute('SELECT 1 FROM halts WHERE period=?',('period:p1',)).fetchone())
        finally:db.close()
        self.assertIn('UNKNOWN',(self.new/'runtime/trading_session.json').read_text())
        self.assertTrue((self.new/'runtime/production_daily_baseline.json').exists())
        self.assertFalse((self.new/'runtime/production-approval.json').exists())

    def test_repeated_launcher_does_not_replace_new_activity(self):
        migrate(self.home)
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        with db:db.execute('INSERT INTO buy_attempts VALUES (?,?,?,?)',('a','today','NEW','now'))
        db.close()
        self.assertEqual(migrate(self.home)['status'],'already_migrated')
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        try:self.assertEqual(db.execute('SELECT symbol FROM buy_attempts').fetchone()[0],'NEW')
        finally:db.close()

    def test_existing_new_order_activity_refuses_overwrite(self):
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        with db:db.execute('INSERT INTO buy_attempts VALUES (?,?,?,?)',('a','today','NEW','now'))
        db.close()
        with self.assertRaisesRegex(RuntimeError,'risk_activity'):migrate(self.home)

    def test_existing_new_authority_refuses_overwrite(self):
        (self.new/'runtime/production-approval.json').write_text('new authorization')
        with self.assertRaisesRegex(RuntimeError,'already_authorized'):migrate(self.home)

    def test_reviewed_cashflows_are_never_overwritten_by_initial_migration(self):
        db=sqlite3.connect(self.new/'pocket_web/live-account.sqlite3')
        with db:
            db.execute('CREATE TABLE cashflows(account TEXT,reference TEXT)')
            db.execute('INSERT INTO cashflows VALUES (?,?)',('a','reviewed-funding'))
        db.close()
        with self.assertRaisesRegex(RuntimeError,'accounting_activity'):migrate(self.home)


if __name__=='__main__':unittest.main()
