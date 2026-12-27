"""Synthetic quote evidence, scheduled collection, isolated read model and account boundaries."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from features import market_quality as quality, quote_rules
from features.quote_rules import ET


class QualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'isolated.db'
        self.db = self.connect()
        self.addCleanup(self.db.close)
        p = patch.object(quality,'get_db_conn',self.connect)
        self.addCleanup(p.stop)
        p.start()
        self.db.executescript("""
            CREATE TABLE account_archives(id INTEGER PRIMARY KEY);
            CREATE TABLE prices(symbol TEXT PRIMARY KEY,price REAL,quote_ts INTEGER,updated_at TEXT,
                                company_name TEXT,day_high REAL,day_low REAL,prev_close REAL,volume INTEGER);
            CREATE TABLE pending_orders(symbol TEXT,status TEXT);
            CREATE TABLE watchlist(symbol TEXT);
            CREATE TABLE holdings(symbol TEXT,qty INTEGER);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,created_at TEXT,type TEXT,symbol TEXT,
                                      qty INTEGER,price REAL,total REAL,fee REAL);
            CREATE TABLE equity_snapshots(id INTEGER PRIMARY KEY,date TEXT,source TEXT,created_at TEXT,
                                          total_assets REAL,holding_val REAL,sp500_close REAL);
            INSERT INTO watchlist VALUES('TEST');
            INSERT INTO holdings VALUES('ABC',10);
            INSERT INTO transactions VALUES(1,'2026-12-24 23:30:00','buy','ABC',10,100,1000,0);
            INSERT INTO equity_snapshots VALUES(1,'2026-12-24','auto','2026-12-25 02:00:12',99900,900,500);
        """)
        self.at = datetime(2026,12,28,6,5,tzinfo=ET)
        quality.initialize(self.db)
        quality.initialize(self.db)
        self.db.commit()

    def connect(self):
        conn=sqlite3.connect(self.path,timeout=.2)
        conn.row_factory=sqlite3.Row
        return conn

    def test_day_boundary(self):
        self.assertEqual(quality.cutoff(self.at),'2026-12-24')
        t=datetime(2026,12,29,5,59,tzinfo=ET)
        self.assertEqual(quality.cutoff(t),'2026-12-24')
        self.assertEqual(quality.cutoff(t+timedelta(minutes=1)),'2026-12-28')
        for moment in (self.at.replace(hour=12),self.at.replace(day=26),self.at.replace(hour=3)):
            self.assertIsNone(quality._claim(self.db,moment))

    def test_no_data_read_only(self):
        self.db.execute('PRAGMA query_only=ON')
        before=self.db.total_changes
        d=quality.report(self.db,self.at)
        self.assertFalse(d['ready'])
        self.assertEqual(d['summary']['missing_prices'],1)
        self.assertEqual(len(d['quotes']),2)
        self.assertEqual(self.db.total_changes,before)

    def test_same_view_and_price_lineage(self):
        with self.db:
            for sym,px in [('ABC',110.),('SPY',501.)]:
                quality.store(self.db,0,sym,'TD',{'2026-12-24':px,'2026-12-28':999.},1,'2026-12-24')
            quality.store(self.db,0,'ABC','TD',{'2026-12-24':990},2,'2026-12-24')
            self.assertEqual(self.db.execute('select count(*) from quality_daily').fetchone()[0],2)
            stamp=int(datetime(2026,12,24,13,tzinfo=ET).timestamp())
            quality.record_evidence(self.db,'2026-12-24',[dict(symbol='ABC',price=109,quote_ts=stamp,qty=10)],500,stamp)
            quality.record_evidence(self.db,'2026-12-24',[],499,stamp)
            self.assertEqual(self.db.execute('select count(*) from quality_ticks').fetchone()[0],2)
        result=quality.report(self.db,self.at)
        self.assertEqual(result['points'][0]['delta'],200)
        self.assertEqual(result['summary']['corrected_pnl'],100)
        self.assertEqual(len(result['checks']),2)
        self.assertEqual(result['checks'][0]['delta'],1)
        self.assertEqual(self.db.execute('select holding_val from equity_snapshots').fetchone()[0],900)
        with self.db:
            self.db.execute('INSERT INTO account_archives VALUES(1)')
        self.assertFalse(quality.report(self.db,self.at)['ready'])
        with self.assertRaises(ValueError):
            quality.store(self.db,0,'ABC','TD',{},1,'2026-12-24')

    def test_conflict_is_not_published(self):
        with self.db:
            for s,src,px in [('ABC','TD',110),('SPY','TD',500),('SPY','AV',510)]:
                quality.store(self.db,0,s,src,{'2026-12-24':px},1,'2026-12-24')
        d=quality.report(self.db,self.at)
        self.assertIsNone(d['points'][0]['spy_pct'])
        self.assertTrue(d['ready'])
        self.assertTrue(any('冲突' in x for x in d['warnings']))

    def test_scheduler_never_holds_lock_and_deduplicates(self):
        def fetch(sym,key,*,size,adjust):
            self.assertEqual(adjust,'none')
            with closing(self.connect()) as writer:
                writer.execute('BEGIN IMMEDIATE')
            return [{'date':'2026-12-24','close':500 if sym=='SPY' else 100}]
        with patch.object(quality.market_bars,'get_daily',side_effect=fetch) as td, \
             patch.object(quality,'_alpha',return_value=({'2026-12-24':500},'ok')) as av:
            self.assertTrue(quality.reconcile(self.at,'mock','mock'))
            self.assertFalse(quality.reconcile(self.at,'mock','mock'))
            self.assertFalse(quality.reconcile(self.at+timedelta(hours=1),'mock','mock'))
            self.assertEqual(td.call_count,2)
            self.assertEqual(av.call_count,1)
        self.assertTrue(quality.report(self.db,self.at)['ready'])

    def test_quota_cooldown_survives_restart(self):
        with patch.object(quality.market_bars,'get_daily',return_value=[]) as td, \
             patch.object(quality.market_bars,'last_status',return_value='limited'), \
             patch.object(quality,'_alpha',return_value=({},'notice')) as av:
            self.assertTrue(quality.reconcile(self.at,'mock','mock'))
            quality.initialize(self.db)
            self.assertFalse(quality.reconcile(self.at+timedelta(hours=1),'mock','mock'))
            self.assertEqual((td.call_count,av.call_count),(1,1))

    def test_quote_missing_fields_never_use_old_day(self):
        at=datetime(2026,12,23,11,tzinfo=ET)
        quote_rules.store_quote(self.db,'ABC',100,at.timestamp(),quote={'pc':90,'l':89,'h':111,'v':100})
        self.assertEqual(self.db.execute('select prev_close from prices').fetchone()[0],90.)
        later=at+timedelta(days=1)
        quote_rules.store_quote(self.db,'ABC',104,later.timestamp(),quote={'pc':0})
        self.assertFalse(quote_rules.store_quote(self.db,'ABC',8,at.timestamp(),quote={'pc':8}))
        self.assertEqual(tuple(self.db.execute('select price,prev_close,volume from prices').fetchone()),(104,None,None))
        d=quality.report(self.db,later)
        self.assertEqual(sum(q['fresh'] for q in d['quotes']),1)

    def test_no_hidden_future_prices_or_bad_numbers(self):
        with self.assertRaises(ValueError):
            quality.store(self.db,0,'SPY','TD',{'2026-12-24':float('inf')},1,'2026-12-24')
        with patch.object(quality.requests,'get') as http:
            http.return_value.status_code=200
            http.return_value.json.return_value={'Information':'demo'}
            self.assertEqual(quality._alpha('SPY','fake'),({},'notice'))
            http.return_value.json.return_value={'Meta Data':{'2. Symbol':'OTHER'}}
            self.assertEqual(quality._alpha('SPY','fake'),({},'invalid_data'))
