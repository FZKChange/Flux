"""Offline request tests with production handlers, an isolated Flask app and temporary SQLite."""
import ast
import json
import logging
import math
import re
import sqlite3
import tempfile
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g, jsonify, request
import database
from database import get_db, get_db_conn, INITIAL_CASH
from features import account_ops, quote_rules, limit_orders, auto_trader, equity_curve, weekly_report
from features import trade_frequency as quota
from features.market_hours import is_market_open, TZ_ET
from features.trade_fees import calc_fees
from features.trade_frequency import can_trade, record_trade
from features.equity_curve import live_position_metrics


class AccountFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for mod, name, value in [(database,'DB_PATH',str(Path(tmp.name)/'account.db')),
                                 (quota,'_tables_ready',False)]:
            binding = patch.object(mod, name, value)
            binding.start()
            self.addCleanup(binding.stop)
        self.now = TZ_ET.localize(datetime(2026,12,23,10))
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(limit_orders.limit_orders_bp)
        # Do not import credentials, logging setup or scheduler entry points.
        code = Path(__file__).resolve().parents[1] / 'app.py'
        names = {'close_db','init_db','api_account','api_trade','_market_order',
                 'api_deposit','api_reset','save_prices','_symbols_to_refresh'}
        funcs = [n for n in ast.parse(code.read_text(encoding='utf8')).body
                 if isinstance(n,ast.FunctionDef) and n.name in names]
        self.scope = dict(globals(), app=self.app, logger=logging.getLogger('test'),
                          now_et=lambda: self.now)
        exec(compile(ast.Module(body=funcs,type_ignores=[]), 'app.py','exec'), self.scope)
        self.scope['init_db']()
        self.scope['init_db']()
        quota.init_tables()
        limit_orders._init_db()
        auto_trader.init_auto_trader_db()
        equity_curve._init_db()
        weekly_report._init_db()
        self.db = get_db_conn()
        self.addCleanup(self.db.close)
        account_ops.init_exit_rule(self.db)
        quote_rules.store_quote(self.db, 'ABC', 100., self.now.timestamp())
        self.db.commit()
        self.client = self.app.test_client()
        self.buy = dict(action='buy',symbol='ABC',qty=2)

    def post(self, route, data, key='one', generation='0'):
        return self.app.test_client().post('/api/'+route, json=data, headers={
            'Idempotency-Key':key,'X-Account-Generation':generation})

    def account(self):
        return self.client.get('/api/account').get_json()

    def scalar(self, query):
        return self.db.execute(query).fetchone()[0]

    def test_real_time_rules(self):
        tick = self.now.timestamp()
        self.assertTrue(quote_rules.is_fresh_quote(100, tick - 900, self.now))
        for epoch in [tick - 901, tick + 5, None, float('inf'), 'garbage']:
            self.assertFalse(quote_rules.is_fresh_quote(100,epoch,self.now))
        for price in [0,-1,None,float('nan'),True]:
            self.assertFalse(quote_rules.is_fresh_quote(price,tick,self.now))
        self.assertFalse(quote_rules.is_fresh_quote(1,tick-31*60,self.now.replace(hour=9,minute=31)))
        closed = TZ_ET.localize(datetime(2026,12,24,13))
        self.assertTrue(quote_rules.is_close_quote(1,closed.timestamp(),closed.date()))
        self.assertFalse(quote_rules.is_close_quote(1,closed.timestamp()-301,closed.date()))

    def test_next_analysis_skips_holiday_weekend(self):
        from features.market_hours import next_analysis_bj
        after = TZ_ET.localize(datetime(2026,12,31,14))
        self.assertEqual(next_analysis_bj(after), '2027-01-04 23:30')

    def test_quote_age_and_calendar_block_market_order(self):
        self.now += timedelta(minutes=16)
        self.assertEqual(self.post('trade', self.buy).status_code,409)
        self.now = TZ_ET.localize(datetime(2027,1,1,10))
        self.assertEqual(self.post('trade', self.buy).status_code,409)
        self.assertEqual(self.scalar('select count(*) from transactions'),0)

    def test_fill_and_retry_once(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(lambda _: self.post('trade',self.buy),range(3)))
        self.assertTrue(all(r.status_code == 200 for r in responses))
        self.assertEqual(self.scalar('select count(*) from transactions'),1)
        self.assertEqual(self.scalar('select count(*) from trade_quota'),1)
        self.assertEqual(self.post('trade',dict(self.buy,qty=1)).status_code,409)
        self.assertEqual(self.account()['cash'],99800)

    def test_last_quota_cannot_be_consumed_twice(self):
        with self.db:
            quota._rollover(self.db)
            quota._set_setting(self.db,quota.SETTING_ACTIVE_LIMIT,1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(lambda k:self.post('trade', self.buy, k).status_code, ('left','right')))
        self.assertEqual(sorted(codes),[200,409])
        self.assertEqual(self.scalar('select count(*) from trade_quota'),1)
        self.assertEqual(self.scalar('select sum(qty) from holdings'),2)

    def test_quota_write_error_rolls_back_fill(self):
        self.db.execute("CREATE TRIGGER reject_quota BEFORE INSERT ON trade_quota BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post('trade',self.buy)
        self.assertEqual(self.scalar('select count(*) from transactions'),0)
        self.assertEqual(self.account()['cash'],100000)

    def test_invalid_funds_and_quantity(self):
        for raw in ['Infinity','NaN',True,0,-1,'abc',1e308,None]:
            self.assertEqual(self.post('deposit',dict(amount=raw)).status_code,400)
        for raw in ['1.0','abc',1.1,-1,True,None,0,10**22]:
            self.assertEqual(self.post('trade',dict(self.buy,qty=raw)).status_code,400)
        self.assertEqual(self.account()['total'],100000)

    def test_cash_flow_does_not_impact_performance(self):
        self.post('trade', self.buy)
        a = self.account()
        for _ in range(2):
            self.assertEqual(self.post('deposit',dict(amount=10000),'top').status_code,200)
        b = self.account()
        self.assertEqual(b['total']-a['total'],10000)
        self.assertEqual(a['return_pct'],b['return_pct'])
        self.assertEqual(a['total_chg'],b['total_chg'])

    def test_reset_archive_and_stale_commands(self):
        self.post('trade',self.buy)
        order = dict(symbol='NEW', order_type='limit_buy',qty=10,target_price=90)
        oid = self.post('orders',order,'o').get_json()['order_id']
        self.assertIn('NEW', self.scope['_symbols_to_refresh'](self.db))
        self.assertEqual(self.account()['frozen_cash'],900)
        self.assertNotEqual(self.post('reset',{},'reset').status_code,200)
        for _ in range(2):
            res=self.post('reset',dict(confirm=True),'reset')
            self.assertEqual(res.get_json()['generation'],1)
        frozen = json.loads(zlib.decompress(self.scalar('select payload from account_archives')))
        self.assertEqual(frozen['pending_orders'][0]['frozen_cash'],900)
        self.assertEqual(len(frozen['transactions']),1)
        self.assertNotEqual(self.client.delete('/api/orders/'+str(oid)).status_code,200)
        self.assertEqual(self.post('orders',order,'o').status_code,409)
        self.assertEqual(self.post('trade',self.buy,'stale').status_code,409)
        self.assertEqual(self.account()['total'],INITIAL_CASH)
        self.assertEqual(self.scalar('select count(*) from trade_quota'),1)

    def test_exit_cancels_protective_sell(self):
        self.post('trade',self.buy)
        order=dict(symbol='ABC',order_type='stop_loss',qty=2,target_price=90)
        self.assertEqual(self.post('orders',order,'protect').status_code,200)
        self.assertEqual(self.post('trade',dict(self.buy,action='sell'),'exit').status_code,200)
        self.assertEqual(self.scalar('select status from pending_orders'),'cancelled')

    def test_old_tick_cannot_replace_current_quote(self):
        row = dict(price=20,prev_close=22,company_name='ABC',market_cap=None,pe_ratio=None,
                   day_high=24,day_low=20,volume=0,updated_at='2026-12-23 11:00:00',
                   quote_ts=int(self.now.timestamp())-1)
        self.scope['save_prices']({'ABC':row})
        self.assertEqual(self.scalar('select price from prices'),100)
        self.scope['save_prices']({'ABC':dict(row,quote_ts=row['quote_ts']+3)})
        self.assertEqual(self.scalar('select price from prices'),20)
