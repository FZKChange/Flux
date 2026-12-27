"""纯快照校验。不访问行情、模型和数据库。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

from features.experiment_inputs import snapshot_marks, validate_buy


def _epoch(when):
    return int(datetime.fromisoformat(when).replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


class ExperimentInputs(unittest.TestCase):
    def setUp(self):
        self.ts = '2026-12-29 00:02:00'  # 美东周一 11:02，上一交易日是 12/24（提前收盘）。
        self.quote = dict(current=50, t=_epoch(self.ts) - 180)
        self.bars = [dict(date=f'2026-12-{d}', close=49) for d in (18, 21, 22, 23, 24)]
        self.tech = dict(ma5=51, ma20=53, ma5_trend='down', recent_5d=self.bars)
        self.row = dict(symbol='ABC', indicators=self.tech, **self.quote)
        self.snap = dict(timestamp_beijing='2026-12-29 00:00:00', prices={'ABC': self.quote},
                         watchlist=[self.row], holdings=[])

    def reason(self):
        return validate_buy(self.snap, 'ABC', self.ts)

    def test_complete_prior_session_or_in_progress_today(self):
        before = deepcopy(self.snap)
        self.assertIsNone(self.reason())
        self.assertEqual(snapshot_marks(self.snap, self.ts), {'ABC': 50})
        self.assertEqual(self.snap, before)
        self.tech['recent_5d'] = self.bars[1:] + [dict(date='2026-12-28', close=50)]
        self.assertIsNone(self.reason())
        self.tech['recent_5d'][-2]['date'] = '2026-12-23'
        self.assertEqual(self.reason(), 'invalid_candles')

    def test_holding_uses_source_quote_not_fallback(self):
        self.snap.update(watchlist=[], holdings=[dict(symbol='ABC', current_price=50, indicators=self.tech)])
        self.assertIsNone(self.reason())
        self.snap['holdings'][0]['current_price'] = 49
        self.assertEqual(self.reason(), 'quote_conflict')
        self.snap['prices'] = {}
        self.assertEqual(self.reason(), 'missing_quote')
        self.assertEqual(snapshot_marks(self.snap, self.ts), {})

    def test_missing_or_future_snapshot(self):
        for raw in (None, [], {}, dict(self.snap, timestamp_beijing='2026-12-29 00:02:01'),
                    dict(self.snap, timestamp_beijing='2026-12-29')):
            self.assertEqual(validate_buy(raw, 'ABC', self.ts), 'missing_snapshot')
            self.assertEqual(snapshot_marks(raw, self.ts), {})
        self.assertEqual(validate_buy(self.snap, 'ABC', 'invalid'), 'missing_snapshot')

    def test_age_limit_at_fill_and_future_quote_at_snapshot(self):
        self.quote['t'] = _epoch(self.ts) - 900
        self.assertIsNone(self.reason())
        for epoch in (_epoch(self.ts) - 901, _epoch(self.ts) - 119, _epoch(self.ts) + 1):
            self.quote['t'] = epoch
            self.assertEqual(self.reason(), 'stale_quote')
            self.assertEqual(snapshot_marks(self.snap, self.ts), {})

    def test_early_close(self):
        self.ts = self.snap['timestamp_beijing'] = '2026-12-25 02:00:00'
        self.quote['t'] = _epoch(self.ts) - 5
        self.assertEqual(self.reason(), 'stale_quote')
        self.assertEqual(snapshot_marks(self.snap, self.ts), {})

    def test_reject_missing_or_nonnumeric_source(self):
        self.assertEqual(validate_buy(self.snap, 'NEW', self.ts), 'missing_quote')
        for quote in (None, True, [], {}, dict(current=50),
                      *(dict(self.quote, current=x) for x in (False, -1, float('nan'), float('inf'), '50')),
                      *(dict(self.quote, t=x) for x in (True, '1000', 0, None))):
            self.snap['prices']['ABC'] = quote
            self.assertEqual(self.reason(), 'missing_quote')
            self.assertEqual(snapshot_marks(self.snap, self.ts), {})

    def test_technical_gaps_do_not_invalidate_weight_marks(self):
        self.snap['prices']['ZZZ'] = dict(current=55, t=1)
        for tech in (None, {}, dict(self.tech, ma5=None), dict(self.tech, ma20=True),
                     dict(self.tech, ma5_trend=None), dict(self.tech, recent_5d=self.bars[2:])):
            self.row['indicators'] = tech
            self.assertEqual(self.reason(), 'missing_indicators')
            self.assertEqual(snapshot_marks(self.snap, self.ts), {'ABC': 50})

    def test_reject_stale_duplicate_holiday_future_and_malformed_bars(self):
        for bar in (None, dict(date='2026-12-24', close=0),
                    *(dict(date=f'2026-12-{d}', close=49) for d in (23, 25, 26, 29))):
            self.bars[-1] = bar
            self.assertEqual(self.reason(), 'invalid_candles')
        self.tech['recent_5d'] = [dict(date=f'2026-12-{d}', close=49) for d in (17, 18, 21, 22, 23)]
        self.assertEqual(self.reason(), 'invalid_candles')
