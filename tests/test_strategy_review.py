import sqlite3
from datetime import date
import unittest
from features.strategy_review import (_trades, _evidence, _replay, experiments, hold_months,
                                      decision_report, monthly_contributors)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.db = db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
          CREATE TABLE transactions(id INTEGER PRIMARY KEY,type TEXT,symbol TEXT,
            qty INTEGER,total REAL,price REAL,fee REAL,created_at TEXT,source TEXT,signal_type TEXT,note TEXT);
          CREATE TABLE ai_trade_logs(id INTEGER PRIMARY KEY,market_snapshot TEXT,actions_taken TEXT,
            status TEXT,triggered_at TEXT);
          CREATE TABLE prices(symbol TEXT, price REAL);
          CREATE TABLE holdings(symbol TEXT,qty INTEGER,avg_cost REAL);
        """)

    def add(self, day, side, qty, price, *, symbol='ABC', fee=0):
        self.db.execute("""INSERT INTO transactions(type,symbol,qty,total,price,fee,created_at)
                         VALUES(?,?,?,?,?,?,?)""",(side,symbol,qty,qty*price,price,fee,day+' 23:30:00'))

    def test_empty_and_no_orders(self):
        self.add('2026-06-01','deposit',1,30000)
        a=decision_report(self.db)
        self.assertTrue(a['ok'])
        self.assertEqual(a['simulations']['rows'][0]['pnl'],0)
        self.assertEqual(a['coverage']['total_trades'],0)

    def test_full_report_does_not_leak_sensitive_source(self):
        self.add('2026-06-01','buy',10,90)
        self.db.executescript("""
           UPDATE transactions SET note='[AI] private';
           INSERT INTO holdings VALUES('ABC',10,90);
           INSERT INTO prices VALUES('ABC',110);
           INSERT INTO ai_trade_logs VALUES(7,'{"timestamp_beijing":"2026-06-01 23:29:50","prices":{}}',
              '[{"action":"buy","price":90,"quantity":10,"symbol":"ABC"}]','success','2026-06-01 23:29:40');
           PRAGMA query_only=ON;
        """)
        r=decision_report(self.db)
        self.assertTrue(r['ok'])
        self.assertNotIn('private',str(r))
        self.assertEqual(r['inputs']['quote'][0]['key'],'no_quote')
        self.assertEqual(r['breakdown']['buys']['total']['pnl'],200)
        self.assertEqual(next(x for x in r['simulations']['rows'] if x['key']=='need_quote')['delta'],-200)

    def test_original_fractions_partial_exit_and_unchanged_cashflow(self):
        self.add('2026-06-01','buy',10,100)
        self.add('2026-06-02','buy',10,80)
        self.add('2026-06-03','sell',10,90,fee=.1)
        self.add('2026-06-04','deposit',1,4000)
        rows=_trades(self.db,{2:1})
        a=_replay(rows,{'ABC':110},'actual')
        self.assertEqual(a['pnl'],199.9)
        b=_replay(rows,{'ABC':110},'no_loss_add')
        self.assertEqual(b['shares']['ABC'],5)
        self.assertEqual(b['pnl'],-.02)
        self.assertEqual(_replay(rows[:-1],{'ABC':110},'actual'),a)
        alt=experiments(rows,{'ABC':110},closes={('ABC','2026-06-04'):115},end='2026-06-04')
        self.assertEqual(alt['rows'][1]['delta'],-199.92)
        self.assertEqual(alt['rows'][1]['close_delta'],-224.92)

    def test_reentry_respects_flat_and_no_shorting(self):
        for d,side,amt in [(1,'buy',100),(2,'sell',110),(3,'buy',130),(4,'sell',100)]:
            self.add(f'2026-06-{d:02d}',side,5,amt)
        rows=_trades(self.db,{1:8,3:7})
        self.assertEqual(_replay(rows,{},'no_quick_return')['pnl'],50)
        self.assertEqual(_replay(rows,{},'weekly')['trades'],2)
        self.assertEqual(_replay(rows,{},'no_add')['pnl'],-100)
        self.assertEqual(_replay(rows,{},'no_add')['shares']['ABC'],0)

    def test_nonevidence_does_not_mislabel_radar(self):
        self.add('2026-06-01','buy',3,100)
        row=_trades(self.db,{1:2})[0]
        self.assertEqual(row['evidence'],'unknown')
        snap=dict(prices={'ABC':{'current':100}},timestamp_beijing='2026-06-01 23:29:59',
            holdings=[],watchlist=[dict(symbol='ABC',indicators=dict(ma5=90,ma20=95,
                recent_5d=[{'date':'2026-06-01'}],ma5_trend='up'))])
        self.assertEqual(_evidence(snap,row),('same_day',True))
        snap['timestamp_beijing']='2026-06-01 23:30:01'
        self.assertEqual(_evidence(snap,row),('unknown',None))

    def test_hold_months_full_exit_and_missing_mark(self):
        self.add('2026-06-29','buy',10,100)
        self.add('2026-07-01','sell',10,103,fee=.2)
        self.add('2026-07-02','buy',1,20,symbol='XYZ')
        rows=_trades(self.db,{1:9,2:3})
        prices={('ABC','2026-06-30'):105,('ABC','2026-07-31'):100}
        june,jul=hold_months(rows,prices,date(2026,8,1))
        self.assertEqual(june['delta'],50)
        self.assertIsNone(jul['delta'])
        self.assertEqual(jul['missing'],1)
        prices['XYZ','2026-07-31']=10
        self.assertEqual(hold_months(rows,prices,date(2026,8,1))[1]['delta'],19.8)

    def test_unchanged_position_needs_no_price_for_difference(self):
        self.add('2026-06-01','buy',10,90)
        self.add('2026-06-02','sell',10,92)
        self.assertEqual(hold_months(_trades(self.db,{}),{},date(2026,7,1))[0]['delta'],20)

    def test_monthly_return_matches_entry_and_prior_marks(self):
        self.add('2026-06-29','buy',10,100)
        self.add('2026-07-01','sell',10,103,fee=.2)
        rows=_trades(self.db,{})
        closes={('ABC','2026-06-30'):105}
        periods=hold_months(rows,closes,date(2026,8,1))
        self.assertIsNone(periods[1]['delta'])
        first,second=monthly_contributors(rows,periods,closes)
        self.assertEqual(first['items'][0]['pnl'],50)
        self.assertEqual(second['items'][0]['pnl'],-20.2)

    def test_combined_quote_cooldown_does_not_reserve_filtered_buys(self):
        self.add('2026-06-01','buy',2,110)
        self.add('2026-06-02','buy',2,105)
        self.add('2026-06-03','buy',2,100)
        rows=_trades(self.db,{1:9,2:9,3:9})
        rows[0]['evidence']='no_quote'
        result=_replay(rows,{'ABC':108},'weekly_quote')
        self.assertEqual(result['skipped'],2)
        self.assertEqual(result['pnl'],6)

    def test_respect_budget_after_skipping_profitable_buys(self):
        self.add('2026-06-01','buy',500,100)
        self.add('2026-06-02','sell',500,200)
        self.add('2026-06-03','buy',1500,100,symbol='OTHER')
        self.db.execute("UPDATE transactions SET source='radar_pick' WHERE id=1")
        alt=_replay(_trades(self.db,{1:1}),{'OTHER':120},'no_radar')
        self.assertEqual(alt['limited'],1)
        self.assertEqual(alt['shares']['OTHER'],1000)
        self.assertEqual(alt['pnl'],20000)
