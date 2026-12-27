"""隔离的日终对账回放，不使用应用数据库、行情接口或真实凭证。"""
from datetime import date
import json
import sqlite3
import unittest

from features.quality_valuation import build_valuation, required_by_day, required_symbols


class Calibration(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transactions (id INTEGER PRIMARY KEY, type TEXT, symbol TEXT,
                qty INTEGER, total REAL, fee REAL, created_at TEXT);
            CREATE TABLE equity_snapshots (id INTEGER PRIMARY KEY, date TEXT UNIQUE,
                source TEXT, created_at TEXT, total_assets REAL, holding_val REAL);
        """)
        self.prices = {}

    def trade(self, stamp, side, qty, total, fee=0., sym='AA'):
        self.db.execute("INSERT INTO transactions(type,symbol,qty,total,fee,created_at) VALUES(?,?,?,?,?,?)",
                        (side, sym, qty, total, fee, stamp))

    def snap(self, day, stamp, cash, held, source='auto'):
        self.db.execute("""INSERT INTO equity_snapshots(date,source,created_at,total_assets,holding_val)
                        VALUES(?,?,?,?,?)""", (day, source, stamp, cash + held, held))

    def check(self, end=None):
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        changes = self.db.total_changes
        result = build_valuation(self.db, self.prices, through=end)
        self.assertEqual(changes, self.db.total_changes)
        self.assertFalse(self.db.in_transaction)
        json.dumps(result, allow_nan=False)
        return result['summary'], result['points']

    def test_empty(self):
        self.assertEqual(required_by_day(self.db), {})
        self.assertEqual(required_symbols(self.db), set())
        s, p = self.check()
        self.assertEqual((s['usable'], p), (0, []))
        self.assertIsNone(s['corrected_pct'])
        self.assertIsNone(s['corrected_drawdown_pct'])

    def test_early_snapshot_later_purchase_must_recut_cash_flow_too(self):
        self.trade('2026-06-12 21:40:00', 'buy', 10, 1000)
        self.snap('2026-06-12', '2026-06-12 21:56:00', 99000, 980)
        self.trade('2026-06-12 22:30:00', 'buy', 20, 2000, 2, 'BB')
        self.trade('2026-06-13 08:00:00', 'deposit', 1, 50000)
        self.snap('2026-06-15', '2026-06-16 04:00:10', 146998, 3200)
        self.prices = {'AA': {'2026-06-12':110, '2026-06-15':110},
                       'BB': {'2026-06-12':105, '2026-06-15':105},
                       'SPY':{'2026-06-12':500, '2026-06-15':505}}
        self.assertEqual(required_by_day(self.db)['2026-06-12'], {'AA','BB','SPY'})
        s, (a,b) = self.check()
        self.assertFalse(a['aligned'])
        self.assertEqual((a['corrected_through'],a['original_through']), (2,1))
        self.assertIn('股数不同',a['reason'])
        self.assertIsNone(a['delta'])
        self.assertEqual(a['total_delta'], 2220)
        self.assertEqual(a['corrected_cash'],96998)
        self.assertEqual(a['corrected_pnl'],198)
        self.assertEqual(a['original_pct'],-2.)
        self.assertAlmostEqual(a['corrected_pct'],100*(3200/3002-1), places=4)
        self.assertEqual(b['corrected_pct'],a['corrected_pct'])
        self.assertAlmostEqual(b['original_pct'],100*(.98*3200/2982-1),places=4)
        self.assertEqual(b['corrected_cash'],146998)
        self.assertEqual(s['unaligned'],1)
        self.assertEqual(s['median_abs_gap'],0.)
        self.assertEqual(s['spy_pct'],1.)
        self.assertEqual(s['comparison'], dict(first_date='2026-06-12', last_date='2026-06-15',
                         position_return_pct=0., price_return_pct=1., excess_pp=-1.))

    def test_compare_only_between_common_closes_and_exclude_deposit(self):
        self.trade('2026-07-06 22:00:00','buy',5,500)
        self.trade('2026-07-08 22:00:00','deposit',1,50000)
        for n in range(6,10):
            self.snap(f'2026-07-0{n}',f'2026-07-{n+1:02} 04:00:01',99500+(50000 if n>=8 else 0),500)
        self.prices={'AA':dict(zip([f'2026-07-0{n}' for n in range(6,10)], [98,110,99,102])),
                     'SPY':{'2026-07-07':400,'2026-07-08':420}}
        s,_=self.check()
        self.assertEqual(s['corrected_pct'],2.)
        self.assertIsNone(s['spy_pct'])
        self.assertEqual(s['comparison'],dict(first_date='2026-07-07',last_date='2026-07-08',
                         position_return_pct=-10.,price_return_pct=5.,excess_pp=-15.))

    def test_same_share_count_different_symbols_never_count_as_pure_revaluation(self):
        self.trade('2026-07-06 22:00:00','buy',5,500)
        self.snap('2026-07-06','2026-07-06 22:05:00',99500,500)
        self.trade('2026-07-06 23:00:00','sell',5,550,1)
        self.trade('2026-07-06 23:01:00','buy',5,1000,0,'BB')
        self.prices = {'BB':{'2026-07-06':180}}
        self.assertEqual(required_symbols(self.db), {'BB','SPY'})
        s, (p,) = self.check()
        self.assertFalse(p['aligned'])
        self.assertIsNone(p['delta'])
        self.assertEqual(p['corrected_pnl'], -51.)
        self.assertAlmostEqual(p['corrected_pct'], (549/500*.9-1)*100)
        self.assertIsNone(s['median_abs_gap'])

    def test_overnight_and_early_close_use_exchange_calendar(self):
        self.trade('2026-12-25 01:59:59','buy',2,200)
        self.snap('2026-12-24','2026-12-25 02:00:00',99800,200)
        self.trade('2026-12-25 02:00:01','buy',1,50,0,'BB')
        self.trade('2026-12-25 23:30:00','sell',2,220,1)
        self.snap('2026-12-25','2026-12-26 05:00:00',99969,50)
        self.snap('2026-12-28','2026-12-29 05:00:00',99969,50)
        self.prices = {'AA':{'2026-12-24':110}, 'BB':{'2026-12-28':60}}
        self.assertEqual(required_by_day(self.db), {'2026-12-24':{'AA','SPY'},'2026-12-28':{'BB','SPY'}})
        self.assertEqual(required_symbols(self.db, date(2026,12,26)), {'AA','SPY'})
        s,(a,b) = self.check()
        self.assertEqual((a['corrected_pnl'], b['corrected_pnl']), (20.,29.))
        self.assertEqual(s['excluded_days'],1)
        self.assertEqual(s['off_hours_trades'],2)
        self.assertEqual((a['off_hours_trades'], b['off_hours_trades']), (0, 2))
        self.assertIn('盘外成交', b['reason'])
        self.assertEqual(s['missing_snapshots'],0)
        self.assertEqual(self.check('2026-12-24')[0]['off_hours_trades'],0)

    def test_exact_close_included_and_timezone_aware_dates(self):
        self.trade('2026-07-06T20:00:00Z','buy',1,100)
        self.trade('2026-07-06T20:00:01Z','buy',1,200)
        self.snap('2026-07-06','2026-07-07 04:00:01',99700,300)
        self.prices = {'AA':{'2026-07-06':99}}
        s,(p,) = self.check()
        self.assertEqual(p['corrected_value'],99.)
        self.assertEqual(p['corrected_pct'],-1.)
        self.assertEqual(p['corrected_pnl'],-1.)
        self.assertEqual(s['off_hours_trades'],1)
        self.assertEqual(s['unaligned'],1)

    def test_close_after_exit_and_deposit(self):
        self.trade('2026-09-01 22:00:00','buy',10,1000,2)
        self.snap('2026-09-01','2026-09-02 04:00:00',98998,1050)
        self.trade('2026-09-02 23:00:00','sell',10,1200,3)
        self.trade('2026-09-03 00:01:00','deposit',1,50000)
        self.snap('2026-09-02','2026-09-03 04:00:00',150195,0)
        self.prices = {'AA':{'2026-09-01':110},'SPY':{'2026-09-01':500}}
        s,(a,b) = self.check()
        self.assertEqual(a['corrected_pnl'],98)
        self.assertEqual(s['corrected_pnl'],195)
        self.assertEqual(b['original_pnl'],195)
        self.assertEqual(b['corrected_value'],0.)
        self.assertEqual(b['corrected_cash'],150195.)
        self.assertAlmostEqual(s['corrected_pct'],(1197/1002-1)*100,places=4)
        self.assertIsNone(s['spy_pct'])
        self.assertIsNone(b['prior_match'])

    def test_same_quantities_delta_sign_previous_close_and_drawdown(self):
        self.trade('2026-12-23 23:00:00','buy',10,1000)
        self.snap('2026-12-23','2026-12-24 05:00:00',99000,990)
        self.snap('2026-12-24','2026-12-25 05:00:00',99000,1080)
        self.snap('2026-12-28','2026-12-29 05:00:00',99000,900)
        self.prices = {'AA':{'2026-12-22':99,'2026-12-23':108,'2026-12-24':90,'2026-12-28':91},
                       'SPY':{'2026-12-23':500,'2026-12-24':512,'2026-12-28':495}}
        s, pts = self.check()
        self.assertEqual(s['prior_matches'],3)
        self.assertEqual(s['prior_eligible'],3)
        self.assertEqual([p['delta'] for p in pts],[90.,-180.,10.])
        self.assertEqual(s['median_abs_gap'],90.)
        self.assertEqual(s['corrected_pct'],-9.)
        self.assertEqual(s['corrected_drawdown_pct'],-16.6667)
        self.assertEqual(s['spy_pct'],-1.)
        self.assertEqual(s['corrected_pnl'],-90.)

    def test_missing_manual_invalid_quotes_and_spy_gaps(self):
        self.trade('2026-06-08 22:00:00','buy',1,100)
        self.snap('2026-06-08','2026-06-09 04:00:00',99900,120)
        self.snap('2026-06-09','2026-06-09 23:00:00',99900,150,'manual')
        self.snap('2026-06-11','2026-06-12 04:00:00',99900,130)
        self.snap('2026-06-12','2026-06-13 04:00:00',99900,100)
        self.prices = {'AA':{'2026-06-08':110,'2026-06-12':100},
                       'SPY':{'2026-06-11':500,'2026-06-12':510}}
        for bad in (None, False, True, 0, -1, float('nan'), float('inf'), '123'):
            self.prices['AA']['2026-06-11']=bad
            s,pts=self.check()
            self.assertEqual([s['total'],s['usable'],s['missing_snapshots'],s['missing_prices']], [3,2,2,1])
            self.assertEqual(pts[3]['missing'],['AA'])
            self.assertIsNone(pts[3]['corrected_pct'])
            self.assertIsNone(pts[3]['original_pct'])
            self.assertIsNone(pts[0]['spy_pct'])
            self.assertEqual(s['corrected_pct'],0.)
            self.assertEqual(s['corrected_drawdown_pct'],-9.0909)
            self.assertEqual(s['original_drawdown_pct'],-16.6667)
            self.assertEqual(s['spy_first_day'],'2026-06-12')

    def test_unmatched_snapshot_does_not_distort_next_return(self):
        self.trade('2026-08-10 22:00:00','buy',1,100)
        self.snap('2026-08-10','2026-08-11 04:00:00',88000,700)
        self.snap('2026-08-11','2026-08-12 04:00:00',99900,100)
        self.prices={'AA':{'2026-08-10':300,'2026-08-11':110}}
        s,(a,b)=self.check()
        self.assertEqual(s['unmatched'],1)
        self.assertIsNone(a['corrected_pct'])
        self.assertEqual(s['corrected_pct'],10.)
        self.assertEqual(s['corrected_drawdown_pct'],0.)
        self.assertEqual(b['original_pct'],0.)

    def test_balance_time_repair_separate_from_position_difference(self):
        # 盘中记录被收盘值覆盖，但 created_at 仍留在最后一笔买入之前。
        self.trade('2026-07-06 22:00:00','buy',5,500)
        self.snap('2026-07-06','2026-07-06 22:02:00',99000,1000)
        self.trade('2026-07-06 23:30:00','buy',5,500)
        self.prices={'AA':{'2026-07-06':110}}
        s,(p,) = self.check()
        self.assertEqual(s['timing_adjusted'],1)
        self.assertTrue(p['timing_adjusted'])
        self.assertTrue(p['aligned'])
        self.assertEqual(p['original_through'],2)
        self.assertEqual(p['delta'],100.)
        self.assertEqual(p['corrected_pct'],10.)
        self.assertIn('按余额匹配',p['reason'])

    def test_zero_positions_need_no_prices_and_do_not_imply_a_stale_mark(self):
        self.trade('2026-06-12 21:40:00','deposit',1,100)
        self.snap('2026-06-12','2026-06-13 04:00:00',100100,0)
        self.assertEqual(required_symbols(self.db),{'SPY'})
        s,(p,) = self.check()
        self.assertEqual(s['prior_eligible'],0)
        self.assertIsNone(p['prior_match'])
        self.assertIsNone(s['median_abs_gap'])
        self.assertEqual(p['corrected_pnl'],0.)
        self.assertEqual(p['corrected_pct'],0.)

    def test_caller_transaction_stays_open(self):
        self.trade('2026-06-12 21:40:00','buy',1,100)
        self.snap('2026-06-12','2026-06-13 04:00:00',99900,100)
        self.assertTrue(self.db.in_transaction)
        build_valuation(self.db, {'AA':{'2026-06-12':100}})
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(required_by_day(self.db), {})


if __name__ == '__main__':
    unittest.main()
