from __future__ import annotations
from datetime import UTC,datetime,timedelta
from pathlib import Path
import tempfile
import unittest
from nasdaq_auto_trader.models import AccountSnapshot
from nasdaq_auto_trader.pocket_store import PocketStore
from nasdaq_auto_trader.pocket_cashflows import parse_cashflows

NOW=datetime(2026,10,18,14,tzinfo=UTC)
HEADER='reference,occurred_at,currency,amount_usd,kind\n'


class CashflowAccountingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.store=PocketStore(self.root)
        self.store.observe('a',AccountSnapshot(60,60,60),NOW)
        self.store.begin_period('a',{'consent_id':'p','started_at':NOW.isoformat(),
            'expires_at':(NOW+timedelta(days=30)).isoformat()},60)
    def csv(self,amount,reference='txn-1',minutes=1):
        return HEADER+f"{reference},{(NOW+timedelta(minutes=minutes)).isoformat()},USD,{amount},{'deposit' if amount>0 else 'withdrawal'}\n"
    def record(self,text):
        return self.store.import_cashflows('a',text,'Reviewed broker export',True,NOW+timedelta(minutes=5))
    def test_withdrawal_does_not_become_loss(self):
        self.record(self.csv(-10))
        self.assertEqual(self.store.loss_block('a',50,60,NOW+timedelta(minutes=5)),'')
        result=self.store.cashflow_performance('a',50,NOW+timedelta(minutes=5))
        self.assertEqual(result['adjusted_equity_change_usd'],0)
    def test_deposit_cannot_hide_real_loss(self):
        self.record(self.csv(50))
        self.assertEqual(self.store.loss_block('a',100,60,NOW+timedelta(minutes=5)),'pocket_loss_or_period_limit')
    def test_only_proven_false_halt_is_corrected(self):
        self.assertEqual(self.store.loss_block('a',50,60,NOW+timedelta(minutes=3)),'pocket_loss_or_period_limit')
        result=self.record(self.csv(-10))
        self.assertEqual(len(result['corrected_false_loss_halts']),2)
        self.assertEqual(self.store.loss_block('a',50,60,NOW+timedelta(minutes=5)),'')
    def test_actual_loss_survives_withdrawal_correction(self):
        self.store.loss_block('a',48,60,NOW+timedelta(minutes=3))
        self.record(self.csv(-10))
        self.assertEqual(self.store.loss_block('a',48,60,NOW+timedelta(minutes=5)),'pocket_loss_or_period_limit')
    def test_later_deposit_reinstates_previously_hidden_loss(self):
        self.store.loss_block('a',50,60,NOW+timedelta(minutes=3))
        self.record(self.csv(-10))
        self.record(self.csv(10,'txn-2',2))
        with self.store.db() as db:self.assertTrue(db.execute('SELECT 1 FROM halts WHERE account=?',('a',)).fetchone())
    def test_legacy_halt_without_evidence_is_never_erased(self):
        with self.store.db() as db:db.execute('INSERT INTO halts VALUES (?,?)',('a','period:p'))
        self.record(self.csv(-10))
        self.assertEqual(self.store.loss_block('a',60,60,NOW+timedelta(minutes=5)),'pocket_loss_or_period_limit')
    def test_duplicate_id_is_idempotent_and_conflict_rolls_back_batch(self):
        first=self.record(self.csv(-10));self.assertEqual(first['imported'],1)
        second=self.record(self.csv(-10));self.assertEqual(second['already_recorded'],1)
        text=self.csv(5,'new')+self.csv(-11).split('\n',1)[1]
        with self.assertRaisesRegex(ValueError,'conflict'):self.record(text)
        self.assertEqual(self.store.external_flows('a',NOW,NOW+timedelta(minutes=5)),-10)
    def test_account_scope_restart_and_timezone(self):
        self.record(self.csv(-10))
        restarted=PocketStore(self.root);restarted.period_id='p'
        self.assertEqual(restarted.external_flows('a',NOW,NOW+timedelta(minutes=5)),-10)
        self.assertEqual(restarted.external_flows('b',NOW,NOW+timedelta(minutes=5)),0)
    def test_invalid_source_currency_future_nan_and_inverted_sign(self):
        for text in (self.csv(-10).replace('USD','KRW'),self.csv(-10).replace('withdrawal','deposit'),
                     self.csv(-10).replace(',-10,',',NaN,'),self.csv(-10,minutes=60)):
            with self.assertRaises(ValueError):self.record(text)
        with self.assertRaises(ValueError):self.store.import_cashflows('a',self.csv(-10),'broker',False,NOW+timedelta(minutes=5))
    def test_flow_before_baseline_is_not_subtracted_twice(self):
        self.record(self.csv(50,minutes=-1))
        self.assertEqual(self.store.external_flows('a',NOW,NOW+timedelta(minutes=5)),0)


if __name__=='__main__':unittest.main()
