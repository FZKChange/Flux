"""美东交易日、收盘估值与周报测试。全部使用合成数据和独立的临时数据库。"""
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from features import equity_curve as curve
from features import market_hours as market
from features import weekly_report as weekly

ET = ZoneInfo('America/New_York')


def et(text):
    return datetime.fromisoformat(text).replace(tzinfo=ET)


class SessionTests(unittest.TestCase):
    def test_holidays_and_special_observances(self):
        for day in ('2025-01-09', '2026-06-19', '2026-07-03', '2026-12-25',
                    '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26',
                    '2027-05-31', '2027-06-18', '2027-07-05', '2027-09-06',
                    '2027-11-25', '2027-12-24', '2028-01-17', '2028-02-21',
                    '2028-04-14', '2028-05-29', '2028-06-19', '2028-07-04',
                    '2028-09-04', '2028-11-23', '2028-12-25', '2029-03-30'):
            with self.subTest(day=day):
                self.assertFalse(market.is_trading_day(date.fromisoformat(day)))
                self.assertFalse(market.is_market_open(et(day + ' 10:30')))
                self.assertFalse(curve._in_close_window(et(day + ' 16:00')))
        # 2028 元旦落在周六，前后两个工作日都交易。
        for day in ('2027-12-31', '2028-01-03', '2026-07-02', '2027-07-02'):
            self.assertTrue(market.is_market_open(et(day + ' 15:59:59')))
            self.assertFalse(market.is_market_open(et(day + ' 16:00')))

    def test_calendar_expiry_is_visible_and_does_not_loop(self):
        with patch.object(market, 'now_et', return_value=et('2030-03-04 10:00')):
            self.assertFalse(market.is_market_open())
            status = market.get_market_status()
            self.assertTrue(status['calendar_update_due'])
            self.assertIn('待更新', status['next_open_cn'])

    def test_all_early_closes(self):
        for day in ('2026-11-27', '2026-12-24', '2027-11-26', '2028-07-03',
                    '2028-11-24', '2029-07-03', '2029-11-23', '2029-12-24'):
            close = et(day + ' 13:00')
            with self.subTest(day=day):
                self.assertEqual(market.market_close_time(close.date()), time(13))
                self.assertTrue(market.is_market_open(close - timedelta(microseconds=1)))
                self.assertFalse(market.is_market_open(close))
                self.assertTrue(market.just_closed(close))
                self.assertFalse(market.just_closed(close + timedelta(minutes=1)))
                with patch.object(market, 'now_et', return_value=close):
                    self.assertEqual(market.get_market_status()['status'], 'after_hours')
                with patch.object(market, 'now_et', return_value=close + timedelta(hours=4)):
                    self.assertEqual(market.get_market_status()['status'], 'closed')

    def test_timezone_and_dst(self):
        for bj, utc in [('2027-03-12 22:30', '2027-03-12 14:30'),
                        ('2027-03-15 21:30', '2027-03-15 13:30'),
                        ('2027-11-05 21:30', '2027-11-05 13:30'),
                        ('2027-11-08 22:30', '2027-11-08 14:30')]:
            opened = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
            self.assertFalse(market.is_market_open(opened - timedelta(seconds=1)))
            self.assertTrue(market.is_market_open(opened))
            self.assertTrue(market.is_market_open(opened.astimezone(market.TZ_CN)))
            self.assertEqual(market.cn_to_et(datetime.fromisoformat(bj)), opened)
        with self.assertRaises(ValueError):
            market.is_market_open(datetime(2027, 3, 15, 10))

    def test_week_end_is_actual_final_session(self):
        for close in (et('2026-11-27 13:00'), et('2026-12-24 13:00'),
                      et('2027-12-23 16:00'), et('2028-11-24 13:00')):
            self.assertIsNone(weekly._closed_week_end(close - timedelta(seconds=1)))
            self.assertEqual(weekly._closed_week_end(close), close.date())
            self.assertEqual(weekly._closed_week_end(close + timedelta(days=1)), close.date())
        self.assertIsNone(weekly._closed_week_end(et('2028-07-03 13:00')))


class CloseAndReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.close = et('2026-11-27 13:00')
        self.epoch = int(self.close.timestamp())
        for module in (curve, weekly):
            self._patch(module, 'get_db_conn', self.connect)
        self._patch(weekly, 'REPORTS_DIR', folder.name)
        self._patch(curve, '_finnhub_key', None)
        self.refresh = self._patch(curve, 'refresh_for_close')
        self.clock = self._patch(curve, 'now_et', return_value=self.close)
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE holdings (symbol TEXT, qty INTEGER, avg_cost REAL);
            CREATE TABLE prices (symbol TEXT, price REAL, quote_ts INTEGER);
            CREATE TABLE pending_orders (status TEXT, frozen_cash REAL);
            CREATE TABLE account (id INTEGER, cash REAL);
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY, type TEXT, qty INTEGER, total REAL, fee REAL, created_at TEXT
            );
            CREATE TABLE ai_trade_logs (status TEXT, triggered_at TEXT, actions_taken TEXT);
            INSERT INTO account VALUES (1, 99000);
            INSERT INTO holdings VALUES ('ABC', 10, 100);
            INSERT INTO transactions VALUES (1, 'buy', 10, 1000, 0, '2026-11-24 00:00:00');
        """)
        curve._init_db()
        weekly._init_db()

    def _patch(self, module, name, *args, **kwargs):
        replacement = patch.object(module, name, *args, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def connect(self):
        db = sqlite3.connect(self.folder / 'synthetic.db', timeout=0.5)
        db.row_factory = sqlite3.Row
        return db

    def price(self, epoch, value=110):
        self.db.execute('DELETE FROM prices')
        self.db.execute("INSERT INTO prices VALUES ('ABC', ?, ?)", (value, epoch))
        self.db.commit()

    def test_no_cost_fallback_or_stale_close(self):
        self.assertIsNone(curve.take_snapshot())  # 无报价
        for epoch in (None, self.epoch - 86400, self.epoch - 301, self.epoch + 121):
            self.price(epoch)
            self.assertIsNone(curve.take_snapshot())
        self.price(self.epoch, 0)
        self.assertIsNone(curve.take_snapshot())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM equity_snapshots').fetchone()[0], 0)

    def test_refresh_before_lock_and_restart_retry(self):
        self.price(self.epoch - 3600)
        self.clock.return_value = self.close + timedelta(minutes=33)
        # 回调会经由独立连接写入价格，若持有写锁就会超时。
        self.refresh.side_effect = lambda: self.price(self.epoch)
        saved = curve.take_snapshot()
        self.assertEqual(saved['source'], 'auto')
        self.assertEqual(saved['holding_val'], 1100)
        self.assertIsNone(saved['sp500_close'])
        self.assertTrue(curve._has_close_snapshot('2026-11-27'))
        self.assertIsNone(curve.take_snapshot(force=True))
        self.assertIsNone(curve.take_snapshot('2026-11-26'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM equity_snapshots').fetchone()[0], 1)

    def test_watcher_retries_invalid_then_deduplicates_on_restart(self):
        self.price(self.epoch - 86400)
        ticks = self._patch(curve, 'time')
        self.refresh.side_effect = [None, None]

        def advance(_):
            if ticks.sleep.call_count == 1:
                self.price(self.epoch)
            else:
                raise StopIteration

        ticks.sleep.side_effect = advance
        with self.assertRaises(StopIteration):
            curve._close_watcher_loop()
        self.assertTrue(curve._has_close_snapshot('2026-11-27'))
        self.assertEqual(self.refresh.call_count, 2)
        with self.assertRaises(StopIteration):
            curve._close_watcher_loop()
        self.assertEqual(self.refresh.call_count, 2)

    def test_automatic_snapshot_rejects_outside_recovery_window(self):
        self.price(self.epoch)
        for current in (self.close - timedelta(seconds=1), self.close + timedelta(hours=1),
                        et('2026-11-28 16:01')):
            self.clock.return_value = current
            self.assertIsNone(curve.take_snapshot())
        self.refresh.assert_not_called()

    def test_spy_requires_source_timestamp_and_valid_close(self):
        self._patch(curve, '_finnhub_key', 'offline')
        get = self._patch(curve._requests, 'get')
        get.return_value.status_code = 200
        for epoch in (None, self.epoch - 86400, self.epoch - 301, self.epoch + 121):
            get.return_value.json.return_value = {'c': 500, 't': epoch}
            self.assertIsNone(curve._fetch_spy_price(self.close.date()))
        get.return_value.json.return_value = {'c': 500, 't': self.epoch}
        self.assertEqual(curve._fetch_spy_price(self.close.date()), 500)

    def test_activity_half_open_et_window_excludes_deposits(self):
        self.db.execute('DELETE FROM transactions')
        # 冬季美东周一 00:00 至周五提前收盘 13:00，对应北京时间周一 13:00 至周六 02:00。
        for stamp in ('2026-11-23 12:59:59', '2026-11-23 13:00:00',
                      '2026-11-28 01:59:59', '2026-11-28 02:00:00'):
            self.db.execute("""
                INSERT INTO transactions (type, qty, total, fee, created_at)
                VALUES ('sell', 1, 10, 0.25, ?)
            """, (stamp,))
            self.db.execute("INSERT INTO ai_trade_logs VALUES ('success', ?, '[{}]')", (stamp,))
        self.db.execute("""
            INSERT INTO transactions (type, qty, total, fee, created_at)
            VALUES ('deposit', 1, 10000, 0, '2026-11-24 10:00:00')
        """)
        result = weekly._week_activity(self.db, [], date(2026, 11, 23), self.close.date(), False)
        self.assertEqual(result, dict(trade_count=2, buy_count=0, sell_count=2, total_fees=.5,
                                      ai_trigger_count=2, ai_executed_count=2))

    def test_old_empty_actions_not_counted_as_execution(self):
        self.db.execute("INSERT INTO ai_trade_logs VALUES ('success', '2026-11-24 12:00:00', '[]')")
        report = weekly._week_activity(self.db, [], date(2026,11,23), self.close.date(), False)
        self.assertEqual(report['ai_trigger_count'], 1)
        self.assertEqual(report['ai_executed_count'], 0)

    def test_partial_activity_stops_at_manual_snapshot_in_summer(self):
        for stamp in ('2026-07-06 11:59:59', '2026-07-06 12:00:00',
                      '2026-07-06 23:10:00', '2026-07-06 23:10:01'):
            self.db.execute("INSERT INTO ai_trade_logs VALUES ('analysis_only', ?, '[]')", (stamp,))
        history = [dict(date='2026-07-06', source='manual', created_at='2026-07-06 23:10:00')]
        result = weekly._week_activity(self.db, history, date(2026, 7, 6), date(2026, 7, 6), True)
        self.assertEqual(result['ai_trigger_count'], 2)
        self.assertEqual(result['ai_executed_count'], 0)

    def test_completed_week_waits_for_auto_close_and_preserves_old_files(self):
        start, end = date(2026, 11, 23), self.close.date()
        self.db.executescript("""
            CREATE TABLE account_archives (id INTEGER PRIMARY KEY);
            INSERT INTO account_archives VALUES (7);
        """)
        old = self.folder / 'weekly_2026-11-23_to_2026-11-27.md'
        old.write_text('existing archive', encoding='utf-8')
        self.price(self.epoch - 3600)
        curve.take_snapshot(force=True)
        self.assertIsNone(curve.take_snapshot())
        self.assertIsNone(weekly._generate_report(start, end, False))
        self.price(self.epoch)
        curve.take_snapshot()
        # 让 SQLite 默认写入的本机时间对齐合成交易日。
        self.db.execute("UPDATE equity_snapshots SET created_at='2026-11-28 02:00:10'")
        self.db.commit()
        report = weekly._generate_report(start, end, False)
        self.assertEqual(report['total_return_pct'], 10)
        self.assertEqual(report['trade_count'], 1)
        self.assertTrue(Path(report['file_path']).name.endswith('_after_7.md'))
        self.assertEqual(old.read_text(encoding='utf-8'), 'existing archive')

        # 历史计数重算发生在内存中，读接口不更改归档。
        self.db.execute('UPDATE weekly_reports SET trade_count=42')
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        row = self.db.execute('SELECT * FROM weekly_reports').fetchone()
        history, _ = weekly.position_history(self.db)
        self.assertEqual(weekly._recalibrated_report(row, history, self.db)['trade_count'], 1)
        self.assertEqual(self.db.execute('SELECT trade_count FROM weekly_reports').fetchone()[0], 42)


if __name__ == '__main__':
    unittest.main()
