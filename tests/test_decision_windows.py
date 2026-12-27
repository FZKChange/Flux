"""In-memory regression tests for AI decision event windows. No network or credentials."""
from datetime import date, datetime
import json
import sqlite3
import unittest

from features.decision_windows import close_prices, decision_windows
from features.quote_rules import ET


class WindowsTests(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,type TEXT,symbol TEXT,
                price REAL,created_at TEXT,signal_type TEXT);
            CREATE TABLE ai_trade_logs(market_snapshot TEXT);
        """)
        self.ids = set()

    def trade(self, side='buy', sym='TEST', price=100, stamp='2026-06-12 23:30:00', signal=None):
        tx = self.db.execute('INSERT INTO transactions VALUES(NULL,?,?,?,?,?)',
                             (side, sym, price, stamp, signal))
        self.ids.add(tx.lastrowid)
        return tx.lastrowid

    def log(self, at, **fields):
        snapshot = json.dumps(dict(timestamp_beijing=at, **fields))
        self.db.execute('INSERT INTO ai_trade_logs VALUES(?)', (snapshot,))

    def bars(self, data, at='2026-07-23 23:30:00', name='watchlist'):
        items = [dict(symbol=sym, indicators=dict(recent_5d=[
            dict(date=day, close=price) for day, price in quotes.items()
        ])) for sym, quotes in data.items()]
        self.log(at, **{name:items})

    def report(self, as_of=date(2026, 7, 31)):
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        before = self.db.total_changes
        result = decision_windows(self.db, self.ids, as_of=as_of)
        json.dumps(result, allow_nan=False)
        self.assertEqual(before, self.db.total_changes)
        self.db.rollback()
        self.db.execute('PRAGMA query_only=OFF')
        for side in ('buy', 'sell'):
            part = result[side]
            self.assertEqual(part['eligible']+part['excluded'], part['total'])
            for group in ('windows','intraday','monthly','groups'):
                for row in part[group]:
                    self.assertEqual(row['eligible'], row['n']+row['pending']+row['missing'])
                    self.assertLessEqual(row['spy_n'], row['n'])
        return result

    def test_holidays_counted_in_sessions_and_aligned_peer(self):
        self.trade(signal='trend_follow')
        # Jun 19 and Jul 3 are exchange holidays. Day 5 is Monday Jun 22.
        self.bars({'TEST':{'2026-06-12':110, '2026-06-18':70, '2026-06-22':121,
                           '2026-06-29':99, '2026-07-14':130},
                   'SPY':{'2026-06-12':200, '2026-06-22':210}})
        buy = self.report()['buy']
        five, ten, twenty = buy['windows']
        self.assertEqual([x['mean_pct'] for x in (five, ten, twenty)], [21, -1, 30])
        self.assertEqual((five['paired_mean_pct'],five['spy_mean_pct'],five['excess_pp']),(10,5,5))
        self.assertIsNone(ten['excess_pp'])
        self.assertEqual(buy['groups'][0]['group'],'trend_follow')

    def test_conflicting_closes_rejected_even_when_one_is_repeated(self):
        self.trade()
        for price in (100,101,100):
            self.bars({'TEST':{'2026-06-22':price,'2026-06-23':111}})
        r = self.report()
        self.assertEqual(r['conflicts'], 1)
        self.assertEqual(r['buy']['windows'][0]['missing'], 1)
        self.assertEqual(close_prices(self.db, as_of=date(2026,7,31)), {('TEST','2026-06-23'):111})

    def test_same_day_kline_and_future_observation_do_not_leak(self):
        self.trade()
        self.bars({'TEST':{'2026-06-22':99}}, '2026-06-23 00:03:00', 'holdings')  # Jun 22 ET
        self.bars({'TEST':{'2026-06-22':132}}, '2026-06-24 00:03:00', 'holdings')
        self.assertEqual(self.report(date(2026,6,22))['buy']['windows'][0]['pending'],1)
        self.assertEqual(self.report(datetime(2026,6,23,11,59,tzinfo=ET))['buy']['windows'][0]['missing'],1)
        self.assertEqual(self.report(date(2026,6,23))['buy']['windows'][0]['mean_pct'],32)
        self.assertEqual(self.report(date(2026,6,11))['buy']['total'],0)

    def test_invalid_bars_bad_snapshots_and_missing_data(self):
        self.trade()
        for raw in ('invalid','[]','null','{"timestamp_beijing":"?"}'):
            self.db.execute('INSERT INTO ai_trade_logs VALUES(?)',(raw,))
        self.bars({'TEST':{'2026-06-22':False,'2026-06-19':150,'2026-06-21':123,
                            '2026-06-29':0,'2026-07-14':float('nan'),'bogus':2}})
        self.log('2026-06-22 23:31:00',holdings=[dict(symbol='TEST',current_price=111)])
        result = self.report()
        self.assertEqual(result['close_count'], 0)
        self.assertIsNone(result['last_date'])
        self.assertIsNone(result['buy']['windows'][0]['mean_pct'])
        self.assertIsNone(result['buy']['intraday'][0]['mean_pct'])

    def test_sell_keeps_underlying_sign_and_missing_pair_is_not_zero(self):
        self.trade('sell',signal='stop_loss')
        self.trade('sell',sym='OTHER',signal='rebalance')
        self.bars({'TEST':{'2026-06-12':100,'2026-06-22':120},
                   'OTHER':{'2026-06-22':70},
                   'SPY':{'2026-06-12':100,'2026-06-22':99}})
        row = self.report()['sell']['windows'][0]
        self.assertEqual((row['n'],row['mean_pct'],row['median_pct'],row['positive_pct']), (2,-5,-5,50))
        self.assertEqual((row['spy_n'],row['excess_pp']), (1,21))

    def test_month_in_eastern_time_and_unmatched_excluded(self):
        self.trade(stamp='2026-07-01 00:30:00',signal='radar_entry')
        self.ids.remove(self.trade(stamp='2026-07-02 00:30:00'))
        self.trade(side='deposit')
        self.trade(stamp='2026-06-19 23:30:00')  # full holiday
        self.trade(stamp='2026-06-30 21:29:59')  # pre-market
        self.trade(price=0)
        part=self.report()['buy']
        self.assertEqual((part['total'],part['eligible'],part['excluded']), (4,1,3))
        self.assertEqual(part['monthly'][0]['month'],'2026-06')
        self.assertEqual(part['groups'][0]['group'],'radar_entry')

    def test_intraday_picks_nearest_time_never_next_day(self):
        self.trade()
        self.log('2026-06-12 23:29:59',prices={'SPY':{'current':100}})
        self.log('2026-06-12 23:30:01',prices={'SPY':{'current':120}})  # too late
        self.log('2026-06-22 23:22:00',prices={'TEST':{'current':110}})
        self.log('2026-06-22 23:32:00',prices={'TEST':{'current':99},'SPY':{'current':106}})
        self.log('2026-06-30 23:30:00',watchlist=[dict(symbol='TEST',current=110)])
        buy=self.report()['buy']
        first=buy['intraday'][0]
        self.assertEqual((first['unstamped'],first['mean_pct'],first['excess_pp']),(1,-1,-7))
        self.assertEqual(buy['intraday'][1]['missing'],1)
        self.assertEqual(buy['windows'][0]['missing'],1)

    def test_invalid_times_or_stale_quote_do_not_fall_back_to_untimed(self):
        self.trade()
        tick = datetime(2026,6,22,11,30,tzinfo=ET).timestamp()
        for t in (None,False,0,tick-901,tick+1):
            self.log('2026-06-22 23:30:00',prices={'TEST':dict(current=199,t=t)})
        self.log('2026-06-22 17:00:00',prices={'TEST':dict(current=199)})
        self.assertEqual(self.report()['buy']['intraday'][0]['n'],0)
        self.log('2026-06-22 23:30:00',prices={'TEST':dict(current=101,t=tick-5)})
        first=self.report()['buy']['intraday'][0]
        self.assertEqual((first['unstamped'],first['mean_pct']),(0,1))

    def test_early_close_and_year_boundary(self):
        self.trade(stamp='2026-12-25 01:59:59')
        self.trade(stamp='2026-12-25 02:00:00')
        self.bars({'TEST':{'2027-01-04':105}}, '2027-01-05 23:30:00')
        part=self.report(date(2027,1,5))['buy']
        self.assertEqual((part['eligible'],part['excluded']),(1,1))
        self.assertEqual(part['windows'][0]['mean_pct'],5)
        self.assertEqual(part['windows'][1]['pending'],1)

    def test_unknown_calendar_and_empty_ai_log_table(self):
        self.db.execute('DROP TABLE ai_trade_logs')
        self.trade(stamp='2029-12-31 23:30:00')
        buy=self.report(date(2030,1,10))['buy']
        self.assertEqual(buy['windows'][0]['calendar_gap'],1)
        self.assertIsNone(buy['windows'][0]['positive_pct'])
        with self.assertRaises(ValueError):
            decision_windows(self.db,self.ids,as_of=datetime(2030,1,10))
