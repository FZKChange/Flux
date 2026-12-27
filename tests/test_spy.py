"""共同区间、缺失报价与超额收益的回归用例。"""
import unittest

from features.position_returns import benchmark_summary, compare_spy, spy_price


def row(day, position, price, **extra):
    return dict(date=f'2026-12-{day:02d}', position_index=position,
                sp500_close=price, **extra)


class BenchmarkTest(unittest.TestCase):
    def test_clean_quotes(self):
        for invalid in [None, False, True, 'N/A', 0, -3, 'nan', 'inf', float('-inf')]:
            with self.subTest(value=invalid):
                self.assertIsNone(spy_price(invalid))
        self.assertEqual(spy_price('501.23'), 501.23)

    def test_match_dates_and_rebase_both(self):
        rows = [row(1, 1, None, is_baseline=True),
                row(2, .99, None), row(3, 1.2, 500),
                row(4, 1.25, 0), row(7, 1.32, 520),
                row(8, 1.35, None), row(9, 1.5, None, is_live=True)]
        result = benchmark_summary(rows)
        self.assertEqual(result['observations'], 2)
        self.assertEqual(result['missing_count'], 3)
        self.assertEqual(result['comparison'], dict(
            first_date='2026-12-03', last_date='2026-12-07',
            position_return_pct=10., price_return_pct=4., excess_pp=6.))
        self.assertEqual(rows[0]['position_index'], 1)
        self.assertIsNone(rows[1]['sp500_close'])

    def test_no_comparison_with_invalid_endpoints(self):
        self.assertIsNone(benchmark_summary([])['comparison'])
        self.assertIsNone(benchmark_summary([row(2, 1, 1)])['comparison'])
        for start, end in [(row(1, 1, 10), row(1, 1, 11)),
                           (row(2, 1, 10), row(1, 1, 11)),
                           (row(1, 0, 10), row(2, 1, 11)),
                           (row(1, 1, 0), row(2, 1, 11)),
                           (row(1, 1, 10), row(2, 1, None))]:
            self.assertIsNone(compare_spy(start, end))

    def test_exclude_unmatched_live_and_baseline_even_if_price_set(self):
        rows = [row(1, 1, 501, is_baseline=True), row(2, 1, 505),
                row(2, 1.02, 511, is_live=True)]
        summary = benchmark_summary(rows)
        self.assertEqual(summary['observations'], 1)
        self.assertIsNone(summary['comparison'])

    def test_round_only_final_excess(self):
        result = compare_spy(row(1, 1, 100), row(2, 1.02356, 102.344))
        self.assertEqual(result['position_return_pct'], 2.36)
        self.assertEqual(result['price_return_pct'], 2.34)
        self.assertEqual(result['excess_pp'], .01)

    def test_flat_after_exit_and_deposit_does_not_hide_market_move(self):
        first = row(1, 1.12, 500, net_deposits=0)
        last = row(2, 1.12, 525, net_deposits=50_000)
        result = compare_spy(first, last)
        self.assertEqual(result['position_return_pct'], 0)
        self.assertEqual(result['price_return_pct'], 5)
        self.assertEqual(result['excess_pp'], -5)
        last['net_deposits'] = 0
        self.assertEqual(compare_spy(first, last), result)
