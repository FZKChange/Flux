"""Synthetic end-to-end tests. Never open the project database or contact the network."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask, g
from features import equity_curve as curve, experiments as exp, experiment_tracking as tracker
from features.quote_rules import ET


def moment(d, hour=16):
    return datetime.fromisoformat(d).replace(hour=hour, tzinfo=ET)


class Experiments(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / 'forward.db'
        for module in (curve, tracker):
            p = patch.object(module, 'get_db_conn', self.connect)
            self.addCleanup(p.stop)
            p.start()
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE account_archives(id INTEGER PRIMARY KEY);
          CREATE TABLE account(id INTEGER PRIMARY KEY,cash REAL);
          INSERT INTO account VALUES(1,9000);
          CREATE TABLE holdings(symbol TEXT PRIMARY KEY,qty INTEGER,avg_cost REAL);
          CREATE TABLE prices(symbol TEXT PRIMARY KEY,price REAL,quote_ts INTEGER);
          CREATE TABLE pending_orders(status TEXT,frozen_cash REAL);
          CREATE TABLE transactions(id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT,type TEXT,
              symbol TEXT,qty INTEGER,price REAL,total REAL,fee REAL,source TEXT,note TEXT);
          CREATE TABLE ai_trade_logs(id INTEGER PRIMARY KEY,triggered_at TEXT,status TEXT,actions_taken TEXT,market_snapshot TEXT);
          INSERT INTO transactions VALUES(1,'2026-11-10 23:31:00','buy','AA',10,100,1000,0,'manual','');
          INSERT INTO holdings VALUES('AA',10,100);
          INSERT INTO prices VALUES('AA',90,NULL);
        """)
        curve._init_db()
        self.db.execute("""INSERT INTO equity_snapshots(date,total_assets,cash,holding_val,sp500_close,created_at)
                         VALUES('2026-12-24',9880,9000,880,500,'2026-12-25 02:02:00')""")
        self.db.commit()
        self.now = moment('2026-12-26')
        self.archive = {('SPY','2026-12-24'):500, ('AA','2026-12-24'):90}

    def connect(self):
        db = sqlite3.connect(self.file, timeout=.3)
        db.row_factory = sqlite3.Row
        return db

    def boot(self):
        with self.db, patch.object(exp, 'close_prices', return_value=self.archive):
            self.db.execute('BEGIN IMMEDIATE')
            exp.initialize(self.db, self.now)

    def report(self):
        with self.db:
            before = self.db.total_changes
            data = exp.report(self.db, self.now)
            self.assertEqual(before, self.db.total_changes)
            return data

    def snapshot(self, d='2026-12-28', force=False, spy=510):
        self.now = moment(d)
        self.db.execute('UPDATE prices SET quote_ts=?', (int(self.now.timestamp()),))
        self.db.commit()
        with patch.object(curve, 'refresh_for_close'), patch.object(curve, '_fetch_spy_price', return_value=spy), \
                patch.object(curve, 'now_et', return_value=self.now):
            return curve.take_snapshot(force=force)

    def fill(self, side='buy', *, eligible=True, link=True):
        px, qty, ts = (90., 1, '2026-12-28 23:32:00') if side == 'buy' else (120., 10, '2026-12-28 23:32:00')
        delta = qty if side == 'buy' else -qty
        self.db.execute('UPDATE account SET cash=cash-?', (delta * px,))
        self.db.execute('UPDATE holdings SET qty=qty+?', (delta,))
        self.db.execute('DELETE FROM holdings WHERE qty=0')
        txid = self.db.execute("""INSERT INTO transactions(created_at,type,symbol,qty,price,total,fee,source,note)
            VALUES(?,?,'AA',?,?,?,0,'holding','[AI] simple')""", (ts, side, qty, px, qty*px)).lastrowid
        item = dict(transaction_id=txid if link else txid+1, symbol='AA', action=side, quantity=qty,
                    price=px, total=qty*px, reason='simple', frozen_at_execution=0)
        tech = dict(ma5=90, ma20=99, ma5_trend='down',
                    recent_5d=[dict(date='2026-12-'+d, close=90) for d in ('18','21','22','23','24')])
        data = dict(timestamp_beijing='2026-12-28 23:31:00',
                    prices={'AA':dict(current=px, t=int(moment('2026-12-28',10).timestamp())+30*60+59)} if eligible else {},
                    holdings=[dict(symbol='AA', current_price=px, indicators=tech)])
        self.db.execute("""INSERT INTO ai_trade_logs(triggered_at,status,actions_taken,market_snapshot)
                         VALUES('2026-12-28 23:30:00','success',?,?)""", (json.dumps([item]),json.dumps(data)))
        self.db.commit()

    def test_start_reconciliation_idempotent_and_read_only(self):
        self.boot()
        d = self.report()
        self.assertEqual(d['days'], 0)
        self.assertEqual(d['review'], [dict(symbol='AA',days=44,pnl_pct=-10.,unrealized=-100.,entry_reason=None)])
        self.assertEqual([a['equity'] for a in d['accounts']], [9900]*3)
        self.assertIn('+20.00', d['warnings'][0])
        self.db.execute('UPDATE prices SET price=1000')
        self.db.commit()
        self.boot()
        self.assertEqual(self.report(), d)
        app = Flask(__name__)
        app.register_blueprint(curve.equity_curve_bp)
        with app.test_request_context('/api/equity/experiments'), patch.object(curve,'now_et',return_value=self.now):
            g.db = self.db
            res = app.full_dispatch_request()
            self.assertEqual(res.get_json(), d)
            self.assertTrue(res.cache_control.no_store and res.cache_control.private)

    def test_unverified_start_and_manual_snapshot_cannot_seed(self):
        self.archive.clear()
        self.boot()
        self.assertFalse(self.report()['ready'])
        self.snapshot(force=True)
        self.assertFalse(self.report()['ready'])
        self.snapshot()
        self.assertEqual(self.report()['start_day'],'2026-12-28')

    def test_close_only_once_and_immutable_ai_evidence(self):
        self.boot()
        self.fill()
        self.db.execute('UPDATE prices SET price=100')
        self.db.commit()
        self.assertEqual(self.report()['pending'],1)
        self.snapshot(force=True)
        self.assertEqual(self.report()['days'],0)
        self.snapshot()
        self.assertIsNone(self.snapshot())
        d = self.report()
        self.assertEqual(d['days'],1)
        self.assertEqual([a['pnl'] for a in d['accounts']], [110.,110.,100.])
        self.assertEqual(d['accounts'][2]['blocked'],dict(no_add=1))
        self.assertEqual(d['series'][1]['spy'],2.)
        self.db.execute("UPDATE ai_trade_logs SET market_snapshot='{}'")
        self.db.commit()
        self.assertEqual(d,self.report())

    def test_radar_missing_quote_cannot_use_later_fill(self):
        self.boot()
        self.fill(eligible=False)
        self.snapshot()
        d = self.report()
        self.assertEqual(len(d['watch']),1)
        self.assertEqual([r['reason'] for r in d['recent']],['missing_quote']*2)

    def test_unverified_ai_never_treated_as_manual(self):
        self.boot()
        self.fill(link=False)
        self.snapshot()
        self.assertEqual([a['trades'] for a in self.report()['accounts']], [1,0,0])

    def test_cash_and_frozen_transfer_excluded_and_missing_spy(self):
        self.boot()
        self.db.executescript("""
            INSERT INTO transactions VALUES(2,'2026-12-28 20:00:00','deposit','CASH',1,2000,2000,0,NULL,'');
            INSERT INTO pending_orders VALUES('pending',500);
            UPDATE account SET cash=cash+1500;
        """)
        self.snapshot(spy=None)
        d = self.report()
        self.assertEqual([a['pnl'] for a in d['accounts']], [0]*3)
        self.assertIsNone(d['series'][-1]['spy'])
        self.assertEqual(d['accounts'][0]['cash'],11000.)

    def test_reset_separate_and_preserves_old_experiment(self):
        self.boot()
        self.db.executescript("""
            INSERT INTO account_archives VALUES(1);
            DELETE FROM transactions;
            DELETE FROM equity_snapshots;
            DELETE FROM holdings;
            UPDATE account SET cash=100000;
        """)
        self.assertFalse(self.report()['ready'])
        self.snapshot()
        self.assertEqual(self.report()['accounts'][0]['equity'],100000.)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM experiment_days').fetchone()[0],2)

    def test_bad_shadow_cannot_prevent_main_close(self):
        self.boot()
        self.db.execute('UPDATE account SET cash=123')
        with self.assertLogs('features.experiments',level='ERROR'):
            self.assertEqual(self.snapshot()['source'],'auto')
        self.assertEqual(self.report()['days'],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM equity_snapshots').fetchone()[0],2)

    def test_track_after_sale_only_valid_mark_network_without_lock(self):
        self.boot()
        self.fill('sell')
        self.snapshot()
        self.assertEqual(self.report()['exits'][0]['pending'],1)
        self.snapshot('2027-01-05')
        day = self.now.date()
        self.assertEqual(tracker.needed(self.db,0,day), ['AA'])
        def quote(s):
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
            return dict(c=150,t=int(self.now.timestamp()))
        with self.assertLogs('features.experiment_tracking',level='WARNING'):
            tracker.track_sold(day, lambda s:dict(c=140,t=1),pause=lambda _:None)
        tracker.track_sold(day,quote,pause=lambda _:None)
        self.assertEqual(tracker.needed(self.db,0,day), [])
        result = self.report()
        self.assertEqual(result['exits'][0]['n'],1)
        self.assertGreater(result['exits'][0]['delta'],149.)
        self.assertEqual(self.db.execute('SELECT price FROM prices').fetchone()[0],90.)
        self.assertEqual([a['pnl'] for a in result['accounts']],[300.]*3)
