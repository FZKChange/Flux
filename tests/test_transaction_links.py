"""离线验证交易记录中的 AI 决策入口。只加载请求处理函数和内存账本。"""
import ast
import json
import logging
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask, jsonify, request


class TransactionLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).resolve().parents[1] / 'app.py'
        funcs = [node for node in ast.parse(source.read_text(encoding='utf8')).body
                 if isinstance(node, ast.FunctionDef) and node.name in ('_require_login', 'api_transactions')]
        cls.handlers = compile(ast.Module(body=funcs, type_ignores=[]), 'app.py', 'exec')

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transactions(id INTEGER PRIMARY KEY, type TEXT, symbol TEXT, qty INTEGER,
                price REAL, total REAL, fee REAL, note TEXT, created_at TEXT);
            CREATE TABLE ai_trade_logs(id INTEGER PRIMARY KEY, triggered_at TEXT, status TEXT,
                actions_taken TEXT);
            INSERT INTO transactions VALUES
                (10, 'buy', 'ABC', 2, 15, 30, 0, '[AI] A', '2026-10-01 23:31:00'),
                (11, 'sell','ABC', 1, 16, 16, 0, '[AI] B', '2026-10-01 23:32:00'),
                (12, 'deposit', '', 1, 10, 10, 0, '', '2026-10-01 23:32:10'),
                (13, 'buy', 'ABC', 2, 15, 30, 0, 'manual', '2026-10-01 23:32:11');
        """)
        self.role = 'viewer'
        app = Flask(__name__)
        app.testing = True
        self.logger = logging.getLogger('transaction-links')
        scope = dict(globals(), app=app, logger=self.logger, get_db=lambda: self.db,
                     _login_enabled=lambda: True, _current_role=lambda: self.role,
                     _AUTH_EXEMPT=set(), _WRITE_METHODS={'POST','DELETE','PATCH','PUT'})
        exec(self.handlers, scope)
        self.client = app.test_client()

    def log(self, key=44):
        actions = [
            dict(symbol='ABC', action='buy', quantity=2, price=15, transaction_id=10),
            dict(symbol='ABC', action='sell', quantity=1, price=16)
        ]
        self.db.execute("INSERT INTO ai_trade_logs VALUES(?, '2026-10-01 23:30:00', 'success', ?)",
                        (key, json.dumps(actions)))
        self.db.commit()

    def linked(self, limit=100):
        self.db.execute('PRAGMA query_only=ON')
        before = self.db.total_changes
        response = self.client.get(f'/api/transactions?limit={limit}&ai_links=1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db.total_changes, before)
        return [(row['id'], row['ai_log_id']) for row in response.get_json()]

    def test_links_opt_in_direct_and_legacy_and_access(self):
        self.log()
        plain = self.client.get('/api/transactions?limit=2').get_json()
        self.assertEqual([row['id'] for row in plain], [13, 12])
        self.assertNotIn('ai_log_id', plain[0])
        queries = []
        self.db.set_trace_callback(queries.append)
        self.assertEqual(self.linked(), [(13, None), (12, None), (11, 44), (10, 44)])
        self.assertFalse(self.db.in_transaction)
        self.assertLess(queries.index('BEGIN'), next(i for i,q in enumerate(queries) if 'FROM transactions' in q))
        self.assertEqual(queries[-1], 'ROLLBACK')
        self.role = None
        self.assertEqual(self.client.get('/api/transactions?ai_links=1').status_code, 401)

    def test_legacy_action_ambiguous_even_outside_requested_page(self):
        self.log()
        self.db.execute("INSERT INTO transactions SELECT 14,type,symbol,qty,price,total,fee,note,created_at "
                        "FROM transactions WHERE id=11")
        self.db.commit()
        self.assertEqual(self.linked(1), [(14, None)])

    def test_use_detail_id_if_distinct_from_sqlite_rowid(self):
        self.db.executescript("""
            DROP TABLE ai_trade_logs;
            CREATE TABLE ai_trade_logs(id INT PRIMARY KEY, triggered_at TEXT, status TEXT, actions_taken TEXT);
        """)
        self.log(301)
        self.db.execute('BEGIN')
        self.assertEqual(self.linked()[-2:], [(11, 301), (10, 301)])
        self.assertTrue(self.db.in_transaction)

    def test_no_log_table_does_not_hide_transactions(self):
        self.db.execute('DROP TABLE ai_trade_logs')
        self.assertEqual(self.linked(), [(13, None), (12, None), (11, None), (10, None)])

    def test_log_error_does_not_hide_transactions_or_leak_partial_matches(self):
        def interrupted(db, *, log_links):
            log_links[10] = 99
            raise sqlite3.OperationalError('private test detail')
        with patch('features.ai_attribution.match_ai_trades', interrupted), self.assertLogs(self.logger) as logs:
            self.assertEqual(self.linked(), [(13, None), (12, None), (11, None), (10, None)])
        self.assertNotIn('private test detail', str(logs.output))
