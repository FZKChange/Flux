"""Offline AI accounting, calendar and lifecycle regressions. Never import app.py."""
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from features import auto_trader as ai, trade_frequency as quota
from features.equity_curve import _curve_payload


class AIRules(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'simulation.db'
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE account(id INTEGER PRIMARY KEY, cash REAL);
            INSERT INTO account VALUES(1,100000);
            CREATE TABLE watchlist(symbol TEXT);
            CREATE TABLE holdings(symbol TEXT PRIMARY KEY, qty INTEGER, avg_cost REAL);
            CREATE TABLE prices(symbol TEXT PRIMARY KEY, price REAL, quote_ts INTEGER, updated_at TEXT, company_name TEXT);
            CREATE TABLE pending_orders(symbol TEXT, frozen_cash REAL, status TEXT);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY, type TEXT, symbol TEXT, qty INTEGER, price REAL,
                total REAL, fee REAL, note TEXT, created_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE equity_snapshots(id INTEGER PRIMARY KEY, date TEXT, created_at TEXT,
                total_assets REAL, holding_val REAL, sp500_close REAL);
        """)
        self.now = datetime(2026, 12, 23, 23, 35, tzinfo=ai.BEIJING_TZ)
        self.stub(ai, '_now_bj', side_effect=lambda: self.now)
        self.stub(ai, 'get_db_conn', side_effect=self.connect)
        self.stub(quota, 'get_db_conn', side_effect=self.connect)
        self.stub(quota, '_tables_ready', new=False)
        self.stub(ai, 'get_active_insights', return_value=[])
        self.stub(ai.time, 'sleep')
        self.stub(ai, '_fetch_candles', return_value=[])
        self.http = self.stub(ai.requests.sessions.Session, 'request')
        self.http.return_value.json.return_value = self.quote()
        self.model = self.stub(ai, '_call_deepseek_with_retry', return_value=('', '{}', {'actions': []}))
        ai.init_auto_trader_db()
        quota.init_tables()
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, FINNHUB_API_KEY='fixture')
        self.app.register_blueprint(ai.auto_trader_bp)

    def stub(self, obj, name, **kw):
        p = patch.object(obj, name, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def value(self, sql, *params):
        return self.db.execute(sql, params).fetchone()[0]

    def quote(self, price=100., age=10):
        return {'c': price, 't': int(self.now.timestamp()) - age}

    def decision(self, actions=None):
        if actions is None:
            actions = [dict(symbol='TEST', action='buy', quantity=10)]
        identifier = ai._create_log('manual', self.now)
        with self.db:
            self.db.execute("UPDATE ai_trade_logs SET proposed_actions=?,status='awaiting_confirm',"
                            "market_snapshot=? WHERE id=?",
                            (json.dumps(actions), '{"prices":{"TEST":{"current":999}}}', identifier))
        return identifier

    def confirm(self, log_id):
        return self.app.test_client().post(f'/api/ai_trade/confirm/{log_id}')

    def test_deposit_and_frozen_cash_leave_performance_unchanged(self):
        self.db.executescript("""
            INSERT INTO transactions(type,symbol,qty,total,fee) VALUES('deposit','CASH',1,10000,0);
            UPDATE account SET cash=107000;
            INSERT INTO pending_orders VALUES('TEST',3000,'pending'),('OLD',8000,'cancelled');
        """)
        snapshot = ai._get_market_snapshot('fixture')
        account = snapshot['account']
        self.assertEqual((account['cash'], account['frozen_cash'], account['total_equity']),
                         (107000, 3000, 110000))
        self.assertIsNone(account['total_return_pct'])
        self.assertEqual(account['position_pnl'], 0)
        self.assertEqual(snapshot['recent_trades_summary'], '')
        self.assertIn('交易笔数：0', snapshot['portfolio_stats'])
        self.http.assert_not_called()

    def test_drawdown_and_pnl_match_curve(self):
        stamp = (datetime.now() - timedelta(days=2)).strftime('%Y-%m-%d')
        with self.db:
            self.db.execute("INSERT INTO transactions(type,symbol,qty,total,fee,price,created_at) "
                            "VALUES('buy','TEST',10,1000,0,100,?)", (stamp + ' 20:00:00',))
            self.db.execute("INSERT INTO equity_snapshots(date,created_at,total_assets,holding_val) "
                            "VALUES(?,?,100100,1100)", (stamp, stamp + ' 23:00:00'))
            self.db.execute("INSERT INTO transactions(type,symbol,qty,total,fee) VALUES('deposit','CASH',1,10000,0)")
            self.db.execute('UPDATE account SET cash=109000')
            self.db.execute("INSERT INTO holdings VALUES('TEST',10,100)")
        self.http.return_value.json.return_value = self.quote(90.)
        snapshot = ai._get_market_snapshot('fixture')
        summary = _curve_payload(self.db)['summary']
        self.assertEqual(snapshot['account']['total_return_pct'], -10.)
        self.assertEqual(snapshot['account']['position_pnl'], -100.)
        self.assertEqual(snapshot['account']['max_drawdown_pct'], 18.18)
        for field in ('total_return_pct', 'position_pnl', 'max_drawdown_pct'):
            self.assertEqual(snapshot['account'][field], summary[field])
        self.assertNotIn('CASH', snapshot['recent_trades_summary'])
        self.assertIn('交易笔数：1', snapshot['portfolio_stats'])

    def test_holiday_and_early_close(self):
        for stamp, opened in [('2026-12-24 12:59', True), ('2026-12-24 13:00', False),
                              ('2027-01-01 10:30', False), ('2026-07-03 11:30', False)]:
            now = datetime.fromisoformat(stamp).replace(tzinfo=ai.ET_TZ)
            self.assertEqual(ai._is_trading_session(now.astimezone(ai.BEIJING_TZ))[0], opened)
        self.now = datetime(2027, 1, 1, 23, 30, tzinfo=ai.BEIJING_TZ)
        ai.run_auto_trade('fixture', 'fixture')
        self.model.assert_not_called()
        self.model.return_value = ('', '{}', {'actions': [dict(symbol='TEST', action='buy', quantity=10)]})
        self.assertEqual(ai._run_analysis(ai._create_log('manual', self.now), '', ''), 'analysis_only')
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)

    def test_expired_confirmation_and_market_close_during_quote(self):
        log_id = self.decision()
        self.now += timedelta(minutes=15)
        self.assertEqual(self.confirm(log_id).status_code, 409)
        self.http.assert_not_called()
        self.now = datetime(2026, 12, 25, 1, 59, tzinfo=ai.BEIJING_TZ)
        log_id = self.decision()
        def cross_close(*_):
            tick = self.quote()
            self.now += timedelta(minutes=1)
            return tick
        with patch.object(ai, '_request_quote', side_effect=cross_close):
            self.assertEqual(self.confirm(log_id).status_code, 409)
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)

    def test_quote_time_and_value_required(self):
        for response in ({'c': 10}, self.quote(age=901), self.quote(age=-100), self.quote(float('inf')),
                         self.quote(float('nan')), self.quote(-1), self.quote(0)):
            with self.subTest(response=response):
                self.http.return_value.json.return_value = response
                log_id = self.decision()
                response = self.confirm(log_id)
                self.assertEqual(response.status_code, 409)
                self.assertFalse(response.get_json()['executed'])
                self.assertEqual(self.value('SELECT status FROM ai_trade_logs WHERE id=?', log_id), 'failed')
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)
        self.assertEqual(self.value('SELECT COUNT(*) FROM trade_quota'), 0)

    def test_sell_net_fees_and_realized_pnl_after_exit(self):
        self.db.executescript("""
            INSERT INTO holdings VALUES('TEST',10,90);
            UPDATE account SET cash=99100;
            INSERT INTO transactions(type,symbol,qty,total,price,fee,created_at)
            VALUES('buy','TEST',10,900,90,0,datetime('now','localtime','-2 days'));
        """)
        log_id = self.decision([dict(symbol='TEST', action='sell', quantity=10)])
        fill = self.confirm(log_id).get_json()['executed'][0]
        self.assertEqual(fill['transaction_id'], self.value("SELECT id FROM transactions WHERE type='sell'"))
        self.assertEqual(json.loads(self.value("SELECT actions_taken FROM ai_trade_logs"))[0]['transaction_id'],
                         fill['transaction_id'])
        self.assertEqual(fill['fee'], ai.calc_fees('sell', 10, 100)['total_fee'])
        self.assertEqual(self.value('SELECT COUNT(*) FROM holdings'), 0)
        self.assertAlmostEqual(self.value('SELECT cash FROM account'), 100100 - fill['fee'])
        account = ai._get_market_snapshot('fixture')['account']
        self.assertAlmostEqual(account['position_pnl'], 100 - fill['fee'])
        self.assertEqual(account['total_return_pct'], round((100 - fill['fee']) / 900 * 100, 2))

    def test_expired_read_does_not_change_archived_status(self):
        log_id = ai._create_log('manual', self.now)
        self.now += timedelta(minutes=16)
        result = self.app.test_client().get(f'/api/ai_trade/status/{log_id}').get_json()
        self.assertEqual(result['status'], 'expired')
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'pending')

    def test_order_cancelled_while_fetching_quote(self):
        log_id = self.decision()
        def cancel(*_):
            reply = self.app.test_client().post(f'/api/ai_trade/cancel/{log_id}')
            self.assertEqual(reply.status_code, 200)
            return self.quote()
        with patch.object(ai, '_request_quote', side_effect=cancel):
            self.assertEqual(self.confirm(log_id).status_code, 409)
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'analysis_only')

    def test_close_before_commit_rolls_back_all_writes(self):
        self.now = datetime(2026, 12, 25, 1, 59, tzinfo=ai.BEIJING_TZ)
        self.http.return_value.json.return_value = self.quote()
        log_id = self.decision()
        def record_then_close(**kwargs):
            quota.record_trade(**kwargs)
            self.now += timedelta(minutes=1)
        with patch.object(ai, 'record_trade', side_effect=record_then_close):
            self.assertEqual(self.confirm(log_id).status_code, 409)
        self.assertEqual(self.value('SELECT cash FROM account'), 100000)
        self.assertEqual(self.value('SELECT COUNT(*) FROM trade_quota'), 0)
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)

    def test_concurrent_confirm_and_cancel_completed(self):
        log_id = self.decision()
        gate = threading.Barrier(2)
        def fetch(*_):
            gate.wait(timeout=5)
            return self.quote(101.)
        with patch.object(ai, '_request_quote', side_effect=fetch), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.confirm, [log_id, log_id]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 1)
        self.assertEqual(self.value('SELECT COUNT(*) FROM trade_quota'), 1)
        self.assertEqual(self.value('SELECT cash FROM account'), 98990)
        self.assertEqual(self.value('SELECT price FROM prices'), 101.)
        self.assertEqual(self.app.test_client().post(f'/api/ai_trade/cancel/{log_id}').status_code, 409)
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'success')
        self.assertEqual(len(json.loads(self.value('SELECT actions_taken FROM ai_trade_logs'))), 1)

    def test_reset_during_quote_cannot_execute_old_task(self):
        log_id = self.decision()
        def reset(*_):
            with self.db:
                self.db.execute('DELETE FROM ai_trade_logs')
            return self.quote()
        with patch.object(ai, '_request_quote', side_effect=reset):
            self.assertEqual(self.confirm(log_id).status_code, 409)
        self.assertGreater(self.decision(), log_id)
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)

    def test_quota_failure_rolls_back_batch(self):
        log_id = self.decision()
        with patch.object(ai, 'record_trade', side_effect=RuntimeError('fixture')):
            with self.assertLogs(ai.logger, level='ERROR'):
                self.assertEqual(self.confirm(log_id).status_code, 500)
        self.assertEqual(self.value('SELECT cash FROM account'), 100000)
        for table in ('holdings', 'transactions', 'trade_quota'):
            self.assertEqual(self.value(f'SELECT COUNT(*) FROM {table}'), 0)
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'failed')

    def test_only_one_remaining_slot(self):
        with self.db:
            self.db.execute("UPDATE settings SET value='1' WHERE key=?", (quota.SETTING_WEEKLY_LIMIT,))
        log_id = self.decision([dict(symbol=s, action='buy', quantity=10) for s in ('AAA', 'BBB')])
        result = self.confirm(log_id).get_json()
        self.assertEqual((len(result['executed']), len(result['errors'])), (1, 1))
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'partial')
        self.assertEqual(self.value('SELECT COUNT(*) FROM trade_quota'), 1)

    def test_window_persists_across_midnight_and_reset(self):
        ai.run_auto_trade('fixture', 'fixture')
        self.assertEqual(self.value('SELECT status FROM ai_trade_logs'), 'analysis_only')
        self.now += timedelta(minutes=30)
        ai.init_auto_trader_db()
        ai.run_auto_trade('fixture', 'fixture')
        with self.db:
            self.db.execute('DELETE FROM ai_trade_logs')
        ai.run_auto_trade('fixture', 'fixture')
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(self.value('SELECT COUNT(*) FROM ai_auto_windows'), 1)

    def test_retry_only_failed_analysis_after_cooldown(self):
        self.model.side_effect = RuntimeError('fixture')
        with self.assertLogs(ai.logger, level='ERROR'):
            ai.run_auto_trade('fixture', 'fixture')
        ai.run_auto_trade('fixture', 'fixture')
        self.assertEqual(self.model.call_count, 1)
        self.now += timedelta(minutes=5)
        self.model.side_effect = None
        self.model.return_value = ('', '{}', {'actions': [dict(symbol='TEST', action='buy', quantity=10)]})
        ai.run_auto_trade('fixture', 'fixture')
        self.now += timedelta(minutes=5)
        ai.run_auto_trade('fixture', 'fixture')
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 1)

    def test_validate_batch_and_final_quantity(self):
        for qty in (True, 0, -1, 0.5, None, '10', 10**25):
            with self.assertRaises(ValueError):
                ai._normalize_actions([dict(symbol='TEST', action='buy', quantity=qty)])
        order = dict(symbol='TEST', action='buy', quantity=1, source='radar_pick')
        self.assertFalse(self.confirm(self.decision([order])).get_json()['executed'])
        with self.db:
            self.db.execute('UPDATE account SET cash=100')
            self.db.execute("INSERT INTO pending_orders VALUES('FROZEN',99900,'pending')")
        self.assertFalse(self.confirm(self.decision()).get_json()['executed'])
        self.assertEqual(self.value('SELECT COUNT(*) FROM transactions'), 0)


if __name__ == '__main__':
    unittest.main()
