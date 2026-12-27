"""只使用临时 SQLite 账本的挂单、并发及 HTTP 重试回归测试。"""

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from features import limit_orders as orders
from features import trade_frequency as quota
from features.market_hours import TZ_ET
from features.trade_fees import calc_fees


def et(value):
    return TZ_ET.localize(datetime.fromisoformat(value))


class OrderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'sim.sqlite'
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.now = et('2026-12-23 10:00')
        for module, name, replacement in (
            (orders, 'get_db_conn', self.connect),
            (orders, 'get_db', lambda: self.db),
            (orders, 'now_et', lambda: self.now),
            (quota, 'get_db_conn', self.connect),
            (quota, '_tables_ready', False),
        ):
            binding = patch.object(module, name, replacement)
            binding.start()
            self.addCleanup(binding.stop)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE account(id INTEGER PRIMARY KEY, cash REAL NOT NULL);
            INSERT INTO account VALUES(1,1000);
            CREATE TABLE holdings(symbol TEXT PRIMARY KEY, qty INTEGER, avg_cost REAL);
            CREATE TABLE prices(symbol TEXT PRIMARY KEY, price REAL, quote_ts INTEGER);
            CREATE TABLE transactions(type TEXT, symbol TEXT, qty INTEGER, price REAL,
                total REAL, fee REAL, note TEXT, source TEXT, signal_type TEXT);
            CREATE TABLE account_archives(id INTEGER PRIMARY KEY);
        """)
        orders._init_db()
        quota.init_tables()
        app = Flask(__name__)
        app.config['TESTING'] = True
        app.register_blueprint(orders.limit_orders_bp)
        self.client = app.test_client()

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def scalar(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    def cash(self):
        return self.scalar('SELECT cash FROM account')

    def status(self, oid):
        return self.scalar('SELECT status FROM pending_orders WHERE id=?', oid)

    def place(self, kind='limit_buy', qty=2, target=100, expiry='gtc', key=None, db=None):
        return orders._place_order(db or self.db, 'ABC', kind, qty, target, expiry, key)

    def tick(self, price, at=None):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO prices VALUES('ABC',?,?)",
                            (price, int((at or self.now).timestamp())))

    def holding(self, qty):
        with self.db:
            self.db.execute("INSERT INTO holdings VALUES('ABC',?,80)", (qty,))

    def together(self, *actions):
        barrier = threading.Barrier(len(actions))

        def run(action):
            with closing(self.connect()) as conn:
                barrier.wait(timeout=5)
                return action(conn)

        with ThreadPoolExecutor(max_workers=len(actions)) as pool:
            return list(pool.map(run, actions))

    def test_invalid_inputs_never_freeze_or_truncate(self):
        body = dict(symbol='ABC', order_type='limit_buy', qty=1, target_price=1)
        invalid = {
            'qty': [True, 0, -1, 1.5, '1.2', [], None, 2**53, 2**63, 'NaN'],
            'target_price': [False, 0, -1, 'nan', 'inf', float('-inf'), [], None, 1e-25],
            'symbol': [None, '', 'ABC<', ['ABC']],
            'order_type': ['other', {}],
            'expire_type': ['week', None],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    response = self.client.post('/api/orders', json={**body, field: value})
                    self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.post('/api/orders', json=[1]).status_code, 400)
        self.assertEqual(self.client.post('/api/orders', json={**body, 'qty': 5, 'target_price': 1e308}).status_code, 400)
        self.assertEqual(self.cash(), 1000)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM pending_orders'), 0)

    def test_retry_origin_and_reset_generation(self):
        body = dict(symbol='abc', order_type='limit_buy', qty='2', target_price='100')
        headers = {'Idempotency-Key': 'intent-1', 'X-Account-Generation': '0'}

        def post(**changes):
            return self.client.post('/api/orders', json={**body, **changes}, headers=headers)

        oid = post().get_json()['order_id']
        self.assertEqual(post().get_json()['order_id'], oid)
        self.assertEqual(post(qty=3).status_code, 409)
        self.assertEqual(self.cash(), 800)
        self.assertNotIn('client_order_id', self.client.get('/api/orders').get_json()[0])
        self.assertEqual(self.client.delete(f'/api/orders/{oid}').status_code, 200)
        self.assertEqual(post().get_json()['status'], 'cancelled')
        self.assertEqual(self.cash(), 1000)
        with self.db:
            self.db.execute('INSERT INTO account_archives(id) VALUES(1)')
            self.db.execute('DELETE FROM pending_orders')
        self.assertEqual(post().status_code, 409)
        self.assertEqual(self.cash(), 1000)
        headers['X-Account-Generation'] = '1'
        self.assertEqual(post().status_code, 200)
        self.assertEqual(self.cash(), 800)

    def test_parallel_retries_and_cancels(self):
        def place(db):
            return self.place(db=db, key='retry-id')
        results = self.together(place, place, place)
        self.assertEqual({r['order_id'] for r in results}, {1})
        self.assertEqual(self.cash(), 800)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM pending_orders'), 1)

        def cancel(db):
            return orders._cancel_order(db, 1)
        results = self.together(cancel, cancel, cancel)
        self.assertEqual(sum(bool(r.get('ok')) for r in results), 1)
        self.assertEqual(self.cash(), 1000)
        self.assertEqual(self.status(1), 'cancelled')

    def test_no_oversubscription_cash_or_shares(self):
        def buy(db):
            return self.place(qty=8, db=db)
        results = self.together(buy, buy)
        self.assertEqual(sum(bool(r.get('ok')) for r in results), 1)
        self.assertEqual(self.cash(), 200)
        self.holding(5)

        def sell(db):
            return self.place('limit_sell', qty=4, db=db)
        results = self.together(sell, sell)
        self.assertEqual(sum(bool(r.get('ok')) for r in results), 1)
        self.assertIn('error', self.place('stop_loss', qty=6))

    def test_parallel_fills_reread_quote_and_status(self):
        self.holding(1)
        self.place()
        stale = self.db.execute('SELECT * FROM pending_orders').fetchone()
        self.tick(120)
        self.assertFalse(orders._fill_order(self.db, stale, 90))
        self.tick(95)

        def fill(db):
            return orders._fill_order(db, stale, 90)
        self.assertEqual(sum(self.together(fill, fill, fill)), 1)
        self.assertFalse(orders._fill_order(self.db, stale, 90))
        self.assertIn('error', orders._cancel_order(self.db, stale['id']))
        self.assertEqual(self.cash(), 810)
        self.assertEqual(self.scalar('SELECT qty FROM holdings'), 3)
        self.assertEqual(self.scalar('SELECT avg_cost FROM holdings'), 90)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 1)
        self.assertEqual(self.scalar('SELECT filled_price FROM pending_orders'), 95)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM trade_quota'), 1)

    def test_cancel_racing_fill_settles_once(self):
        self.place()
        self.tick(95)
        self.together(lambda db: orders._cancel_order(db, 1),
                      lambda db: orders._fill_order(db, {'id': 1}))
        filled = self.status(1) == 'filled'
        self.assertEqual(self.status(1), 'filled' if filled else 'cancelled')
        self.assertEqual(self.cash(), 810 if filled else 1000)
        for table in ('holdings', 'transactions', 'trade_quota'):
            self.assertEqual(self.scalar(f'SELECT COUNT(*) FROM {table}'), int(filled))

    def test_trade_and_quota_failures_roll_back_everything(self):
        self.place()
        self.tick(90)
        for table in ('transactions', 'trade_quota'):
            with self.subTest(table=table):
                self.db.execute(f"""CREATE TRIGGER fail BEFORE INSERT ON {table}
                                    BEGIN SELECT RAISE(ABORT,'test'); END""")
                with self.assertRaises(sqlite3.IntegrityError):
                    orders._fill_order(self.db, {'id': 1})
                self.db.execute('DROP TRIGGER fail')
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(self.cash(), 800)
                self.assertEqual(self.status(1), 'pending')
                self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)
                self.assertEqual(self.scalar('SELECT COUNT(*) FROM holdings'), 0)
                self.assertEqual(self.scalar('SELECT COUNT(*) FROM trade_quota'), 0)
        orders.scan_pending_orders()
        self.assertEqual(self.cash(), 820)
        self.assertEqual(self.status(1), 'filled')

    def test_failed_place_and_refund_do_not_leak(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON pending_orders
                           BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.place()
        self.db.execute('DROP TRIGGER fail')
        self.assertEqual(self.cash(), 1000)
        self.place()
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON account
                           BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            orders._cancel_order(self.db, 1)
        self.assertEqual(self.status(1), 'pending')
        self.assertEqual(self.cash(), 800)

    def test_last_quota_slot_is_atomic(self):
        with self.db:
            quota._set_setting(self.db, quota.SETTING_WEEKLY_LIMIT, 1)
        self.place()
        self.place()
        self.tick(95)
        self.together(lambda db: orders._fill_order(db, {'id': 1}),
                      lambda db: orders._fill_order(db, {'id': 2}))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM pending_orders WHERE status='pending'"), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM trade_quota'), 1)
        self.assertEqual(self.scalar('SELECT qty FROM holdings'), 2)
        self.assertEqual(self.cash(), 610)

    def test_protective_exemption_and_no_overselling(self):
        self.holding(2)
        with self.db:
            quota._set_setting(self.db, quota.SETTING_WEEKLY_LIMIT, 0)
            quota._set_setting(self.db, quota.SETTING_EXEMPT_STOP, 0)
        self.place('stop_loss')
        self.place('take_profit')
        self.assertIn('error', self.place('take_profit'))
        self.tick(100)
        orders.scan_pending_orders()
        self.assertEqual(self.cash(), 1000)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)
        with self.db:
            quota._set_setting(self.db, quota.SETTING_EXEMPT_STOP, 1)
        orders.scan_pending_orders()
        self.assertAlmostEqual(self.cash(), 1200 - calc_fees('sell', 2, 100)['total_fee'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM holdings'), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 1)
        self.assertEqual(self.scalar('SELECT exempt FROM trade_quota'), 1)
        self.assertEqual(quota.get_week_usage(self.db), 0)

    def test_clearance_cancels_other_sells_but_not_winning_order(self):
        # 与应用清仓触发器相同的约束，确保先标记本单成交再删除最后一股。
        self.db.execute("""
            CREATE TRIGGER close_position AFTER DELETE ON holdings BEGIN
                UPDATE pending_orders SET status='cancelled',note='持仓已清空'
                WHERE status='pending' AND symbol=OLD.symbol
                  AND order_type IN ('limit_sell','stop_loss','take_profit');
            END
        """)
        self.holding(2)
        self.place('limit_sell', target=100)
        self.place('stop_loss', target=80)
        self.place('take_profit', target=110)
        self.place('limit_buy', target=85)
        self.tick(105)
        orders.scan_pending_orders()
        self.assertEqual([self.status(i) for i in range(1, 5)],
                         ['filled', 'cancelled', 'cancelled', 'pending'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 1)
        self.assertEqual(quota.get_week_usage(self.db), 1)
        self.tick(75)
        orders.scan_pending_orders()
        self.assertEqual(self.scalar('SELECT qty FROM holdings'), 2)
        self.tick(115)
        orders.scan_pending_orders()
        self.assertEqual(self.scalar('SELECT qty FROM holdings'), 2)

    def test_insufficient_old_reservation_cannot_overdraw(self):
        self.place(qty=10)
        self.tick(100)
        self.assertEqual(self.cash(), 0)
        with patch.object(orders, 'calc_fees', return_value={'total_fee': 1, 'breakdown': 'test'}):
            orders.scan_pending_orders()
        self.assertEqual(self.status(1), 'pending')
        self.assertEqual(self.cash(), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM trade_quota'), 0)

    def test_no_fill_without_open_market_and_fresh_quote(self):
        self.holding(4)
        self.place('stop_loss')
        self.place('limit_buy')
        with self.db:
            self.db.execute("INSERT INTO prices VALUES('ABC',90,NULL)")
        orders.scan_pending_orders()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)
        for at, age in [('2026-12-23 10:00', 30), ('2026-12-23 10:00', -1),
                        ('2026-12-23 09:29', 0), ('2026-12-24 13:00', 1),
                        ('2026-12-25 10:00', 0), ('2026-12-26 10:00', 0)]:
            with self.subTest(at=at, age=age):
                self.now = et(at)
                self.tick(90, self.now - timedelta(minutes=age))
                orders.scan_pending_orders()
                self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)
                self.assertEqual(self.cash(), 800)
        self.now = et('2026-12-28 10:00')
        self.tick(90)
        orders.scan_pending_orders()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 2)

    def test_expiry_session_half_day_holiday_and_restart(self):
        self.now = et('2026-12-24 12:59')
        self.place(expiry='day')
        self.place(expiry='gtc')
        self.tick(95)
        self.now = et('2026-12-24 13:00')
        orders.scan_pending_orders()
        self.assertEqual(self.cash(), 800)
        self.assertEqual(self.status(1), 'expired')
        self.assertEqual(self.status(2), 'pending')
        self.place(expiry='day')
        self.now = et('2026-12-25 11:00')
        self.place(expiry='day')
        for oid in (3, 4):
            self.assertEqual(self.scalar('SELECT expires_on FROM pending_orders WHERE id=?', oid), '2026-12-28')
        self.assertEqual(self.cash(), 400)
        self.now = et('2026-12-28 15:59')
        orders._expire_day_orders()
        self.assertEqual(self.cash(), 400)
        self.now = et('2026-12-29 10:00')
        with patch.object(orders.threading, 'Thread'):
            orders.init_limit_orders()
        orders._expire_day_orders()
        self.assertEqual(self.cash(), 800)
        self.assertEqual(self.status(2), 'pending')
        self.assertEqual(self.status(3), 'expired')
        self.assertEqual(self.status(4), 'expired')

    def test_legacy_day_never_fills_after_restart(self):
        self.place(expiry='day')
        old = et('2026-12-22 15:30').astimezone().strftime('%Y-%m-%d %H:%M:%S')
        with self.db:
            self.db.execute('UPDATE pending_orders SET expires_on=NULL, created_at=?', (old,))
        self.tick(95)
        self.together(lambda db: orders._cancel_order(db, 1),
                      lambda db: orders._fill_order(db, {'id': 1}),
                      lambda db: orders._expire_day_orders())
        self.assertEqual(self.status(1), 'expired')
        self.assertEqual(self.cash(), 1000)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM transactions'), 0)

    def test_unknown_calendar_does_not_freeze_cash(self):
        self.now = et('2030-01-01 12:00')
        self.assertIn('error', self.place(expiry='day'))
        self.assertEqual(self.cash(), 1000)
