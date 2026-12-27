"""用合成账本验证 AI 买入、卖出和清仓三组统计，禁止读写实际数据库。"""
import json
import sqlite3
import unittest

from features.decision_pnl import decision_pnl
from features.trade_attribution import trade_attribution


def by_key(rows):
    return {r['key']: r for r in rows}


class DecisionPnlTests(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE transactions(id INTEGER PRIMARY KEY, type TEXT, symbol TEXT,
                qty INTEGER, total REAL, fee REAL, created_at TEXT, signal_type TEXT, source TEXT, note TEXT);
            CREATE TABLE holdings(symbol TEXT PRIMARY KEY, qty INTEGER, avg_cost REAL);
            CREATE TABLE prices(symbol TEXT PRIMARY KEY, price REAL);
        """)
        self.ids = set()

    def tx(self, side, total, day, *, n=1, symbol='ABC', ai=True, fee=0,
           at='22:00:00', signal='trend_follow', source='watchlist'):
        tid = self.db.execute("""INSERT INTO transactions
            (type,symbol,qty,total,fee,created_at,signal_type,source,note)
            VALUES (?,?,?,?,?,?,?,?,'NEVER_RETURN')""",
            (side, symbol, n, total, fee, '2026-' + day + ' ' + at, signal, source)).lastrowid
        if ai:
            self.ids.add(tid)
        return tid

    def mark(self, qty, avg, price):
        self.db.execute("INSERT INTO holdings VALUES ('ABC',?,?)", (qty, avg))
        self.db.execute("INSERT INTO prices VALUES ('ABC',?)", (price,))

    def report(self):
        self.db.commit()
        self.db.execute('PRAGMA query_only=1')
        r = decision_pnl(self.db, self.ids)
        self.assertTrue(r['ok'], r)
        self.assertNotIn('NEVER_RETURN', json.dumps(r, allow_nan=False))
        for group in ('buys', 'sells', 'cycles'):
            for k, rows in r[group].items():
                if not k.startswith('by_'):
                    continue
                for field in ('count', 'invested', 'realized', 'unrealized', 'pnl', 'fees'):
                    self.assertAlmostEqual(sum(x[field] for x in rows), r[group]['total'][field],
                                           places=4, msg=f'{group}.{k}.{field}')
        return r

    def test_cash_only_missing_ratios(self):
        self.tx('deposit', 10000, '01-04', n=0, ai=False, symbol='CASH')
        r = self.report()
        for key in ('buys', 'sells', 'cycles'):
            self.assertEqual(r[key]['total']['count'], 0)
            self.assertIsNone(r[key]['total']['return_pct'])
        self.assertIsNone(r['cycles']['total']['win_rate_pct'])

    def test_partial_mixed_after_deposit_and_open_position(self):
        self.tx('buy', 300, '06-01', n=3, fee=3)
        self.tx('deposit', 50_000, '06-02', ai=False, symbol='CASH')
        self.tx('buy', 121, '06-03', ai=False)
        self.tx('sell', 240, '06-04', n=2, fee=2)
        self.mark(2, 105.25, 115)
        r = self.report()
        b, s = r['buys']['total'], r['sells']['total']
        self.assertEqual((b['invested'], b['pnl'], b['realized'], b['unrealized'], b['fees']),
                         (303, 48, 27, 21, 4.5))
        self.assertEqual(b['return_pct'], round(4800 / 303, 2))
        self.assertEqual((s['pnl'], s['invested'], s['fees']), (26, 212, 2))
        self.assertEqual(r['cycles']['total']['count'], 0)

    def test_pretrade_cost_includes_fees_partial_sales_and_unmatched_buys(self):
        self.tx('buy', 300, '06-01', n=3, fee=3, ai=False)
        self.tx('sell', 100, '06-02')
        self.tx('buy', 100, '06-03')
        self.tx('buy', 200, '06-04', n=2)
        self.tx('buy', 101, '06-05')
        self.tx('buy', 100.5, '06-08')
        self.tx('sell', 704, '06-09', n=7)
        r = self.report()
        labels = by_key(r['buys']['by_entry'])
        self.assertEqual({k: v['count'] for k, v in labels.items()}, {'add_down':2, 'add_up':1, 'add_flat':1})
        self.assertEqual(r['cycles']['by_origin'][0]['key'], 'mixed')
        self.assertEqual(r['cycles']['ai_by_duration'], [])
        self.assertEqual(r['cycles']['total']['pnl'], -.5)

    def test_timezones_holiday_and_early_close(self):
        self.tx('buy', 100, '07-01', at='00:45:00')  # 美东 6 月 30 日
        self.tx('buy', 90, '07-03')                 # 休市
        self.tx('sell', 85, '11-28', at='02:00:00', signal='stop_loss')  # 黑五 13:00 ET
        self.tx('sell', 110, '12-01', at='23:00:00', signal='take_profit')
        r = self.report()
        self.assertEqual(by_key(r['buys']['by_month'])['2026-06']['count'], 1)
        self.assertEqual(by_key(r['buys']['by_session'])['closed']['count'], 1)
        self.assertEqual(by_key(r['sells']['by_session'])['off_hours']['pnl'], -10)
        self.assertEqual(by_key(r['sells']['by_result'])['win']['pnl'], 15)
        self.assertEqual(by_key(r['sells']['by_month'])['2026-11']['pnl'], -10)
        self.assertEqual(by_key(r['sells']['by_signal'])['take_profit']['pnl'], 15)
        self.assertEqual(r['cycles']['ai_by_session'][0]['key'], 'irregular')
        self.assertEqual(r['cycles']['ai_by_duration'][0]['key'], 'ge60')

    def test_reentry_same_day_and_across_closed_sessions(self):
        self.tx('buy', 100, '06-29')
        self.tx('sell', 120, '07-01')
        self.tx('buy', 100, '07-09')  # 2、6、7、8、9 共 5 个交易日
        self.tx('sell', 90, '07-10')
        self.tx('buy', 100, '07-10')
        self.tx('sell', 100, '07-15')
        self.tx('buy', 100, '07-23')  # 6 个交易日
        self.tx('sell', 97, '08-12')
        c = self.report()['cycles']
        self.assertEqual(by_key(c['ai_by_reentry'])['within5']['count'], 2)
        self.assertEqual(by_key(c['ai_by_reentry'])['later']['pnl'], -3)
        self.assertEqual(by_key(c['ai_by_duration'])['d5_19']['count'], 1)
        self.assertEqual(by_key(c['ai_by_duration'])['d20_59']['count'], 1)
        self.assertEqual(by_key(c['ai_by_result'])['loss']['avg_days'], 10.5)
        self.assertEqual(c['total']['win_rate_pct'], 25)
        self.assertEqual(c['total']['avg_win'], 20)
        self.assertEqual(c['total']['avg_loss'], -6.5)
        self.assertAlmostEqual(c['total']['payoff_ratio'], 20/6.5, places=5)

    def test_pure_mixed_unknown_and_open_do_not_bleed_across_cycles(self):
        self.tx('buy', 110, '07-01', ai=False)
        self.tx('sell', 100, '07-02', ai=False)
        self.tx('buy', 80, '07-06')
        self.tx('sell', 110, '07-07', ai=False)
        self.tx('buy', 200, '07-08', n=2)
        self.tx('sell', 90, '07-09')
        self.tx('sell', 105, '07-10')
        self.tx('buy', 130, '07-13')
        self.mark(1, 130, 150)
        r = self.report()
        c = by_key(r['cycles']['by_origin'])
        self.assertEqual({k: v['pnl'] for k,v in c.items()}, {'ai':-5, 'mixed':30, 'unmatched':-10})
        self.assertEqual(r['cycles']['ai_by_symbol'][0]['count'], 1)
        self.assertEqual(r['buys']['total']['pnl'], 45)
        self.assertEqual(r['sells']['total']['pnl'], -5)

    def test_unknown_tags_grouped_without_exposing_text(self):
        self.tx('buy', 1, '06-01', symbol='NEVER_RETURN', source='NEVER_RETURN', signal='NEVER_RETURN')
        self.tx('sell', 1, '06-02', symbol='NEVER_RETURN', signal=' Stop_Loss ')
        r = self.report()
        for name in ('by_source','by_signal','by_symbol'):
            self.assertEqual(r['buys'][name][0]['key'], 'unknown')
        self.assertEqual(r['sells']['by_signal'][0]['key'], 'stop_loss')

    def test_precision_matches_previous_stage(self):
        self.tx('buy', 10, '06-01', n=3, fee=.003)
        self.tx('buy', 5.55, '06-02', n=2, ai=False)
        self.tx('sell', 12, '06-03', n=3, fee=.012)
        self.tx('buy', 22.22, '06-04', n=7, fee=.0001)
        self.tx('sell', 4, '06-05', fee=.0005)
        self.mark(8, 3.1, 3.23)
        direct = trade_attribution(self.db, source_by_id={i:'ai' for i in self.ids})
        ai, = [r for r in direct['by_source'] if r['source'] == 'ai']
        result = self.report()['buys']['total']
        for field in ('realized', 'unrealized', 'pnl', 'fees'):
            self.assertEqual(result[field], ai[field])

    def test_legacy_schema_and_unmatched_labels(self):
        self.tx('buy', 100, '06-01')
        self.tx('sell', 95, '06-02')
        self.db.executescript("""
            ALTER TABLE transactions RENAME TO original;
            CREATE TABLE transactions AS SELECT id,type,symbol,qty,total,fee,created_at FROM original;
        """)
        self.assertEqual(self.report()['buys']['by_signal'][0]['key'], 'unknown')

    def test_bad_inventory_or_matched_id_suppresses_partial_metrics(self):
        self.tx('buy', 100, '06-01')
        self.assertFalse(decision_pnl(self.db, self.ids)['ok'])
        self.mark(1, 100, 100)
        self.assertFalse(decision_pnl(self.db, {999})['ok'])
