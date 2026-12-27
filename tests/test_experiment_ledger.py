import unittest
from copy import deepcopy

from features.experiment_ledger import replay


def start(**kwargs):
    base = dict(day='2026-09-01', through=0, cash=1000., positions={}, marks={}, spy=500., last_buy={})
    base.update(kwargs)
    return base


def order(i, **kwargs):
    event = dict(id=i, ts='2026-09-02 22:00:00', side='buy', symbol='XYZ',
                 qty=1, price=100., fee=0., ai=True, eligible=True)
    event.update(kwargs)
    return event


def close(i, price=100., **kwargs):
    row = dict(day='2026-09-02', through=i, marks={'XYZ': price}, spy=510.)
    row.update(kwargs)
    return row


class ExperimentLedgerTests(unittest.TestCase):
    def test_isolation_and_stable_baseline(self):
        args = (start(through=2, positions={'XYZ': 1}, marks={'XYZ': 120}),
                [order(2), order(3)], [])
        original = deepcopy(args)
        result = replay(*args)
        for book in result['accounts']:
            self.assertEqual(book['equity'], 1120)
            self.assertEqual(book['pnl'], 0)
            self.assertIsNone(book['exposure_pct'])
        self.assertEqual(len(result['series']), 1)
        args[-1].append(close(2))
        result = replay(*args)
        self.assertEqual(result['accounts'][0]['pnl'], -20)
        self.assertEqual(result['accounts'][0]['trades'], 0)
        self.assertEqual(result, replay(*args))
        self.assertEqual(args[:2], original[:2])

    def test_every_missing_eligibility_fails_closed_in_b_and_c(self):
        first = order(1, eligible=False, reason='no_quote')
        second = order(2)
        del second['eligible']
        result = replay(start(), [first, second, order(3)], [close(3, 105)])
        a, b, c = result['accounts']
        self.assertEqual(a['pnl'], 15)
        for book in (b, c):
            self.assertEqual(book['pnl'], 5)
            self.assertEqual(book['blocked'], {'no_quote': 1, 'unknown': 1})
        self.assertEqual(len(result['recent']), 4)
        self.assertEqual(result['recent'][0]['reason'], 'unknown')

    def test_seeded_rolling_interval_does_not_reset_on_skips(self):
        base = start(last_buy={'XYZ': '2026-08-26 22:00:01'})
        events = [order(1), order(2, ts='2026-09-02 22:00:01'),
                  order(3, ts='2026-09-09 22:00:01')]
        a, b, c = replay(base, events, [close(2), close(3, day='2026-09-09')])['accounts']
        self.assertEqual(a['trades'], 3)
        self.assertEqual(b['blocked'], {'cooldown': 1})
        self.assertEqual(b['trades'], 2)
        self.assertEqual(c['blocked'], {'no_add': 2})
        self.assertEqual(c['trades'], 1)

    def test_reentry_after_full_exit(self):
        trades = [order(1), order(2, side='sell', price=101), order(3)]
        a, b, c = replay(start(), trades, [close(3)])['accounts']
        self.assertEqual(a['holdings'], c['holdings'])
        self.assertEqual(b['holdings'], {})
        self.assertEqual(b['blocked'], {'cooldown': 1})

    def test_limits_exact_thresholds_fees_and_frozen_balance(self):
        for options, expected in [
                (dict(qty=3, frozen=600), {}),
                (dict(qty=3, fee=.01), {'concentration': 1}),
                (dict(qty=2, frozen=700, fee=.01), {'reserve': 1}),
                (dict(qty=2, frozen=700.01), {'reserve': 1}),
                (dict(qty=4, ai=False, eligible=False), {})]:
            with self.subTest(options=options):
                a, b, c = replay(start(), [order(1, **options)], [close(1)])['accounts']
                self.assertEqual(a['trades'], 1)
                self.assertEqual(b['blocked'], expected)
                self.assertEqual(c['blocked'], expected)

    def test_buy_cap_includes_prior_position_at_execution_price(self):
        base = start(cash=900, positions={'XYZ': 1}, marks={'XYZ': 100})
        a, b, c = replay(base, [order(1, qty=2, price=101)], [close(1)])['accounts']
        self.assertEqual(a['pnl'], -2)
        self.assertEqual(b['blocked'], {'concentration': 1})
        self.assertEqual(c['blocked'], {'no_add': 1})

    def test_cap_uses_other_predecision_marks_only(self):
        base = start(cash=900, positions={'OTHER': 1}, marks={'OTHER': 100})
        event = order(1, qty=4, marks={'OTHER': 500})
        for other in (1, 10000):
            row = close(1, marks={'OTHER': other, 'XYZ': 100})
            for book in replay(base, [event], [row])['accounts']:
                self.assertEqual(book['trades'], 1)
            b = replay(base, [order(1, qty=4)], [row])['accounts'][1]
            self.assertEqual(b['blocked'], {'concentration': 1})

    def test_strict_risk_ignores_old_marks_and_requires_only_own_other_stocks(self):
        base = start(cash=900, positions={'OTHER': 1}, marks={'OTHER': 100})
        row = close(1, marks={'OTHER': 100, 'XYZ': 100})
        for marks in ({}, {'OTHER': 0}, {'OTHER': float('nan')}, {'XYZ': 100}):
            event = order(1, strict_marks=True, marks=marks)
            a, b, c = replay(base, [event], [row])['accounts']
            self.assertEqual(a['trades'], 1)
            self.assertEqual(b['blocked'], {'valuation': 1})
            self.assertEqual(c['blocked'], {'valuation': 1})
        good = order(1, strict_marks=True, marks={'OTHER': 100})
        self.assertTrue(all(b['trades'] == 1 for b in replay(base, [good], [row])['accounts']))
        # B 先买 OTHER，C 因已有持仓跳过。卖出一半后 C 不再需要 OTHER 的报价。
        events = [order(1, symbol='OTHER', strict_marks=True),
                  order(2, symbol='OTHER', side='sell'), order(3, strict_marks=True)]
        row['through'] = 3
        a, b, c = replay(base, events, [row])['accounts']
        self.assertEqual(b['blocked'], {'valuation': 1})
        self.assertEqual(c['holdings'], {'XYZ': 1})

    def test_sell_round_half_up_and_reprice_partial_fee(self):
        events = [order(1, qty=3, price=50), order(2, qty=3, price=50),
                  order(3, qty=3, side='sell', price=60, fee=.04)]
        a, b, c = replay(start(), events, [close(3, 45)])['accounts']
        self.assertEqual(a['fees'], .04)
        self.assertEqual(a['pnl'], 14.96)
        for book in (b, c):
            self.assertEqual(book['holdings'], {'XYZ': 1})
            self.assertEqual(book['fees'], .02)
            self.assertEqual(book['pnl'], 14.98)
            self.assertEqual(book['turnover'], 270)
        events.append(order(4, side='sell', qty=3, price=45, fee=.03))
        for book in replay(start(), events, [close(4, marks={})])['accounts']:
            self.assertFalse(book['holdings'])
            self.assertEqual(book['cash'], book['equity'])

    def test_shadow_skipping_winner_cannot_mirror_expensive_manual_order(self):
        events = [order(1, eligible=False), order(2, side='sell', price=1200),
                  order(3, qty=11, ai=False)]
        a, b, c = replay(start(), events, [close(3)])['accounts']
        self.assertEqual(a['pnl'], 1100)
        self.assertEqual(b['trades'], 0)
        self.assertEqual(c['blocked'], {'unknown': 1, 'cash': 1})

    def test_twr_drawdown_exposure_and_spy(self):
        base = start(cash=900, positions={'XYZ': 1}, marks={'XYZ': 100})
        events = [dict(id=1, side='deposit', amount=1100),
                  dict(id=2, side='withdraw', amount=1000)]
        closes = [close(0, 200, spy=None), close(1, 150, day='2026-09-03'),
                  close(2, 150, day='2026-09-04')]
        result = replay(base, events, closes)
        self.assertEqual([pt['spy'] for pt in result['series']], [0, None, 2, 2])
        for book in result['accounts']:
            self.assertEqual(book['pnl'], 50)
            self.assertEqual(book['trades'], 0)
            self.assertEqual(book['return_pct'], 7.5)
            self.assertEqual(book['position_return_pct'], 50)
            self.assertEqual(book['drawdown_pct'], -2.2727)
            self.assertEqual(book['exposure_pct'], round((200/1100 + 150/2150 + 150/1150)*100/3, 2))
        base['spy'] = None
        self.assertTrue(all(p['spy'] is None for p in replay(base, events, closes)['series']))

    def test_flat_resets_position_segment_but_never_adds_income(self):
        events = [order(1), order(2, side='sell', price=110), order(3, ai=False, price=110),
                  order(4, side='sell', price=121), dict(id=5, side='deposit', amount=100000)]
        for book in replay(start(), events, [close(5, marks={})])['accounts']:
            self.assertEqual(book['position_return_pct'], 21)
            self.assertEqual(book['return_pct'], 2.1)
            self.assertEqual(book['pnl'], 21)

    def test_reject_invalid_close_or_ledger(self):
        for events, closes in [
                ([order(1)], [close(1, marks={})]),
                ([order(1)], [close(1, float('nan'))]),
                ([order(1, side='sell')], [close(1)]),
                ([order(1, qty=11)], [close(1)]),
                ([order(1, qty=.5)], [close(1)]),
                ([order(1, price=-1)], [close(1)]),
                ([order(1), order(1)], [close(1)]),
                ([order(1)], [close(2)]),
                ([order(1)], [close(1), close(1)]),
                ([order(1)], [close(1), close(0, day='2026-09-03')])]:
            with self.subTest(events=events, closes=closes), self.assertRaises(ValueError):
                replay(start(), events, closes)
