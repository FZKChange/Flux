"""分批退出只比较卖出净回款与资金机会成本。"""
import unittest
from copy import deepcopy

from features.experiment_exits import exit_report


def _close(day, price, spy=None):
    return dict(day=day, marks={'ABC': price}, spy=spy)


class ExperimentExits(unittest.TestCase):
    def setUp(self):
        # 美东 12/24 提前收盘日前半小时。跳过圣诞、元旦及 1/18 休市。
        self.sale = dict(id=1, ts='2026-12-25 01:30:00', side='sell', symbol='ABC',
                         qty=5, price=100, fee=.03, ai=True, profitable=True)
        self.closes = [_close('2026-12-24', 99, 80), _close('2027-01-04', 110, 82),
                       _close('2027-01-11', 100), _close('2027-01-26', 80, 70)]

    def test_odd_lot_fees_and_exact_sessions(self):
        before = deepcopy((self.sale, self.closes))
        rows = exit_report([self.sale], self.closes)
        self.assertEqual((self.sale, self.closes), before)
        # 原单净卖出 499.97。先卖 3 股净得 299.98，5 日后 2 股净得 219.98。
        # 延后的 199.99 在卖出日能买 2 股 SPY，5 日后净赚 3.98。
        self.assertEqual(rows, [
            dict(days=5, n=1, pending=0, missing=0, delta=19.99, spy_n=1, vs_spy=16.01),
            dict(days=10, n=1, pending=0, missing=0, delta=-.01, spy_n=0, vs_spy=None),
            dict(days=20, n=1, pending=0, missing=0, delta=-40.01, spy_n=1, vs_spy=-19.99),
        ])

    def test_no_roll_forward_and_unfinished_windows(self):
        rows = exit_report([self.sale], [self.closes[0], _close('2027-01-05', 700, 85)])
        self.assertEqual(rows[0], dict(days=5, n=0, pending=0, missing=1,
                                       delta=None, spy_n=0, vs_spy=None))
        self.assertEqual([row['pending'] for row in rows], [0, 1, 1])
        self.assertEqual([row['pending'] for row in exit_report([self.sale], [])], [1, 1, 1])

    def test_ineligible_sales_do_not_count(self):
        rejects = [dict(self.sale, **update) for update in (
            dict(side='buy'), dict(qty=1), dict(ai=False), dict(profitable=False),
            dict(profitable=None), dict(ts='2026-12-25 02:01:00'))]
        for row in exit_report(rejects, self.closes):
            self.assertEqual(row['n'] + row['pending'] + row['missing'], 0)
            self.assertIsNone(row['delta'])

    def test_delayed_sale_price_required_but_spy_optional(self):
        other = dict(self.sale, symbol='XYZ')
        for start in (None, 0, 200):
            self.closes[0]['spy'] = start
            row = exit_report([self.sale, other], self.closes)[0]
            self.assertEqual(row, dict(days=5, n=1, missing=1, pending=0,
                                       delta=19.99, spy_n=0, vs_spy=None))
        self.closes[1]['marks']['ABC'] = float('nan')
        self.assertEqual(exit_report([self.sale], self.closes)[0]['missing'], 1)

    def test_aggregate_with_subsample_for_spy(self):
        second = dict(self.sale, id=2, qty=2, fee=.02, price=60)
        row = exit_report([self.sale, second], self.closes)[0]
        self.assertEqual(row, dict(days=5, n=2, missing=0, pending=0,
                                   delta=69.97, spy_n=1, vs_spy=16.01))
