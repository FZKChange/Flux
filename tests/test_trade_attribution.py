"""个股和交易周期回归测试。只使用 SQLite 内存库。"""
import json
import sqlite3
import unittest

from features.trade_attribution import trade_attribution


class AttributionTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transactions(id INTEGER PRIMARY KEY, type, symbol, qty, total,
                                      fee, created_at, note, source);
            CREATE TABLE holdings(symbol TEXT PRIMARY KEY, qty INTEGER, avg_cost REAL);
            CREATE TABLE prices(symbol TEXT PRIMARY KEY, price REAL);
        """)

    def trade(self, side, qty, total, fee=0., symbol='ONE', day=1):
        return self.db.execute("""
            INSERT INTO transactions(type,symbol,qty,total,fee,created_at,note,source)
            VALUES (?,?,?,?,?,?,'[AI] 仅为测试备注', 'manual')
        """, (side, symbol, qty, total, fee, f'2026-09-{day:02} 22:00:00')).lastrowid

    def hold(self, qty, basis, price=None, symbol='ONE'):
        self.db.execute('INSERT INTO holdings VALUES (?,?,?)', (symbol, qty, basis))
        if price is not None:
            self.db.execute('INSERT INTO prices VALUES (?,?)', (symbol, price))

    def report(self, **kwargs):
        self.db.commit()
        self.db.execute('PRAGMA query_only=1')
        result = trade_attribution(self.db, **kwargs)
        self.assertTrue(result['ok'], result)
        json.dumps(result, allow_nan=False)
        return result

    def test_deposits_and_empty_history(self):
        self.trade('deposit', 0, 80000, symbol='CASH')
        result = self.report(expected_pnl=0)
        self.assertEqual(result['trade_count'], 0)
        self.assertEqual(result['symbols'], [])
        self.assertEqual(result['by_source'], [])
        self.assertEqual(result['pnl'], 0.)
        self.assertIsNone(result['closed']['avg_days'])
        self.assertIsNone(result['closed']['win_rate_pct'])
        self.assertIsNone(result['closed']['payoff_ratio'])

    def test_average_cost_partial_sale_and_mixed_sources(self):
        first = self.trade('buy', 3, 300, 3)  # AI，每股成本 101
        self.trade('deposit', 0, 1000, symbol='CASH')
        self.trade('buy', 1, 121)             # 其他，每股成本 121
        sale = self.trade('sell', 2, 240, 2)    # 卖出净额 238，移动成本 212
        self.hold(2, 105.25, 115)
        r = self.report(expected_pnl=44, source_by_id={first: 'ai', sale: 'ai'})
        self.assertEqual(r['closed']['count'], 0)
        self.assertEqual(r['trade_count'], 3)
        self.assertEqual(r['sales'], [dict(id=sale, symbol='ONE', realized=26.)])
        self.assertEqual(r['symbols'], [dict(symbol='ONE', pnl=44., realized=26., unrealized=18.,
                                             qty=2, fees=5., cost_fallback=False)])
        self.assertEqual(r['by_source'], [
            dict(source='ai', buy_count=1, pnl=48., realized=27., unrealized=21., fees=4.5),
            dict(source='unknown', buy_count=1, pnl=-4., realized=-1., unrealized=-3., fees=.5)])

    def test_new_buy_after_partial_sale_changes_average(self):
        self.trade('buy', 4, 40)
        self.trade('sell', 3, 33)
        self.trade('buy', 4, 70)
        self.trade('sell', 3, 36)
        self.hold(2, 16, 17.5)
        r = self.report(expected_pnl=-6)
        self.assertEqual([row['realized'] for row in r['sales']], [3, -12])
        self.assertEqual((r['realized'], r['unrealized']), (-9, 3))
        self.assertEqual(r['by_source'][0]['source'], 'unknown')

    def test_win_loss_flat_cycles_reentry_and_multiple_symbols(self):
        self.trade('buy', 2, 100, day=1)
        self.trade('sell', 1, 51, 1, day=1)
        self.trade('sell', 1, 71, 1, day=4)   # 赚 20，3 天
        self.trade('buy', 2, 122, day=4)
        self.trade('buy', 1, 74, symbol='TWO', day=5)
        self.trade('sell', 1, 74, symbol='TWO', day=5)  # 平，0 天
        self.trade('sell', 2, 113, 1, day=7)  # 亏 10，3 天
        self.trade('buy', 1, 30, symbol='TWO', day=8)
        self.hold(1, 30, 29, symbol='TWO')   # 未清仓，不参与
        r = self.report(expected_pnl=9)
        self.assertEqual(r['closed'], dict(count=3, wins=1, losses=1, flat=1,
                                           win_rate_pct=33.33, avg_win=20., avg_loss=-10.,
                                           payoff_ratio=2., avg_days=2.))
        self.assertEqual([s['pnl'] for s in r['symbols']], [10., -1.])
        self.assertEqual(r['trade_count'], 8)

    def test_all_wins_ratio_undefined_and_reentry_source_does_not_leak(self):
        self.trade('buy', 3, 1)
        self.trade('sell', 1, .5)
        self.trade('sell', 2, 1)
        latest = self.trade('buy', 2, 30)
        self.hold(2, 15, 18)
        r = self.report(source_by_id={latest: 'ai'})
        self.assertIsNone(r['closed']['payoff_ratio'])
        self.assertIsNone(r['closed']['avg_loss'])
        self.assertEqual(r['closed']['win_rate_pct'], 100.)
        self.assertEqual(r['by_source'][0]['pnl'], 6.)
        self.assertEqual(r['by_source'][1]['pnl'], .5)

    def test_missing_and_zero_quotes_match_home_cost_fallback(self):
        self.trade('buy', 2, 100, .5)
        self.trade('buy', 3, 120, 0., 'TWO')
        self.hold(2, 50.)
        self.hold(3, 40., 0., 'TWO')
        r = self.report(expected_pnl=-.5)
        self.assertEqual(r['cost_fallback_count'], 2)
        self.assertTrue(all(row['cost_fallback'] for row in r['symbols']))

    def test_nonzero_excess_sale_or_untracked_inventory_suppresses_report(self):
        self.trade('buy', 1, 100)
        self.trade('sell', 2, 200)
        self.assertFalse(trade_attribution(self.db)['ok'])
        self.db.execute('DELETE FROM transactions')
        self.hold(1, 5)
        self.assertFalse(trade_attribution(self.db)['ok'])

    def test_ledger_qty_and_account_pnl_must_reconcile(self):
        self.trade('buy', 1, 100)
        self.assertFalse(trade_attribution(self.db)['ok'])
        self.hold(2, 100, 102)
        self.assertFalse(trade_attribution(self.db)['ok'])
        self.db.execute('UPDATE holdings SET qty=1')
        self.assertFalse(trade_attribution(self.db, expected_pnl=2.42)['ok'])
        self.assertTrue(trade_attribution(self.db, expected_pnl=2.)['ok'])

    def test_invalid_order_fields_and_quotes_suppress_metrics(self):
        self.trade('buy', 1, 100)
        self.hold(1, 100, float('inf'))
        self.assertFalse(trade_attribution(self.db)['ok'])
        self.db.execute('UPDATE prices SET price=100')
        for field, value in [('qty', .5), ('type', 'dividend'), ('created_at', None),
                             ('total', float('inf')), ('fee', -1)]:
            with self.subTest(field=field):
                self.db.execute('SAVEPOINT trial')
                self.db.execute(f'UPDATE transactions SET {field}=?', (value,))
                self.assertFalse(trade_attribution(self.db)['ok'])
                self.db.execute('ROLLBACK TO trial')
                self.db.execute('RELEASE trial')


if __name__ == '__main__':
    unittest.main()
