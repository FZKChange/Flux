"""无网络、无模型、内存账本的 AI 成交核对。"""
import json
import sqlite3
import unittest

from features.ai_attribution import ai_attribution, ai_trade_ids, match_ai_trades


class TestAIAttribution(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transactions(id INTEGER PRIMARY KEY, symbol TEXT, type TEXT, qty INTEGER,
                price REAL, total REAL, fee REAL, created_at TEXT, note TEXT, source TEXT, signal_type TEXT);
            CREATE TABLE ai_trade_logs(id INTEGER PRIMARY KEY, triggered_at TEXT, status TEXT,
                actions_taken TEXT, proposed_actions TEXT, raw_reasoning TEXT, raw_decision TEXT,
                trigger_mode TEXT);
        """)

    def fill(self, *, at='2026-11-02 23:35:00', qty=10, side='buy', fee=0,
             source='watchlist', note='[AI] 入场', price=12.3456, signal=None):
        return self.db.execute(
            'INSERT INTO transactions VALUES (NULL,?,?,?,?,?,?,?,?,?,?)',
            ('TEST', side, qty, price, qty * price, fee, at, note, source, signal)).lastrowid

    def log(self, items, status='success', *, at='2026-11-02 23:30:00', mode='auto',
            reasoning=None, raw=None):
        taken = json.dumps(items) if isinstance(items, list) else items
        self.db.execute('INSERT INTO ai_trade_logs VALUES(NULL,?,?,?,?,?,?,?)',
                        (at, status, taken, json.dumps([self.action()]), reasoning, raw, mode))

    @staticmethod
    def action(**changes):
        item = dict(symbol='TEST', action='buy', quantity=10, price=12.3456, reason='入场')
        item.update(changes)
        return item

    def test_empty_and_deposit(self):
        self.fill(side='deposit')
        summary, ids = match_ai_trades(self.db)
        self.assertEqual(ids, set())
        self.assertEqual(summary['total_trades'], 0)
        self.assertIsNone(summary['coverage_pct'])
        self.assertTrue(all(v == 0 for k, v in summary.items() if k != 'coverage_pct'))

    def test_mixed_partial_execution_counts_batches_and_actual_fees(self):
        buy = self.fill()
        sell = self.fill(side='sell', fee=.04, source=None)
        self.fill(source='manual')
        self.fill(side='deposit')
        self.log([self.action(total=123.46, transaction_id=buy),
                  self.action(action='sell', fee=0)], 'partial', mode='manual')
        self.db.execute('PRAGMA query_only=ON')
        summary, ids = match_ai_trades(self.db)
        self.assertEqual(ids, {buy, sell})
        self.assertEqual(ids, ai_trade_ids(self.db))
        self.assertEqual(summary, ai_attribution(self.db))
        self.assertEqual(summary['executed_logs'], 1)
        self.assertEqual(summary['fees'], .04)
        self.assertEqual(summary['coverage_pct'], 66.67)
        self.assertEqual((summary['buys'], summary['sells']), (1, 1))
        self.assertEqual((summary['direct_matches'], summary['legacy_matches']), (1, 1))
        self.assertEqual(summary['unmatched_trades'], 1)
        self.assertNotIn('入场', json.dumps(summary, ensure_ascii=False, allow_nan=False))

    def test_proposals_failures_and_empty_actions_never_match(self):
        self.fill()
        for status in ('failed', 'analysis_only', 'pending', 'awaiting_confirm'):
            self.log([self.action()], status)
        self.log([], 'analysis_only')
        self.log([], 'success')
        self.log(None, 'pending')
        self.log([], 'failed')
        summary, ids = match_ai_trades(self.db)
        self.assertFalse(ids)
        self.assertEqual(summary['total_logs'], 8)
        self.assertEqual(summary['empty_logs'], 2)
        self.assertEqual(summary['failed_logs'], 2)
        self.assertEqual(summary['executed_logs'], 0)
        self.assertEqual(summary['malformed_logs'], 1)

    def test_reconstructed_logs_not_independent(self):
        self.fill()
        self.log([self.action()], reasoning='[补录] 从示例交易流水重建的决策')
        self.log([self.action()], raw='{"reasoning_summary":"[补录记录] 该批次共 1 笔交易"}')
        summary, ids = match_ai_trades(self.db)
        self.assertEqual(summary['backfilled_logs'], 2)
        self.assertFalse(ids)

    def test_duplicate_logs_and_duplicate_fills_are_ambiguous(self):
        self.fill()
        self.log([self.action()])
        self.log([self.action()])
        summary, ids = match_ai_trades(self.db)
        self.assertFalse(ids)
        self.assertEqual(summary['ambiguous_actions'], 2)
        self.assertEqual(summary['unmatched_actions'], 2)
        self.db.execute('DELETE FROM ai_trade_logs WHERE id=2')
        self.fill()
        summary, ids = match_ai_trades(self.db)
        self.assertFalse(ids)
        self.assertEqual(summary['ambiguous_actions'], 1)

    def test_same_price_same_quantity_split_executions_need_distinct_ids(self):
        a, b = self.fill(), self.fill()
        self.log([self.action(transaction_id=a), self.action(transaction_id=b)])
        self.assertEqual(ai_trade_ids(self.db), {a, b})
        self.log([self.action(transaction_id=b)])
        self.assertEqual(ai_trade_ids(self.db), {a})

    def test_wrong_link_never_falls_back_to_time_and_same_quantity(self):
        trade = self.fill(signal='test')
        self.log([self.action(transaction_id=trade + 1), self.action(transaction_id=trade, price=12.35),
                  self.action(transaction_id=trade, signal_type='stop_loss'),
                  self.action(transaction_id=trade, source='holding'),
                  self.action(transaction_id=trade, total=124),
                  self.action(transaction_id=trade, reason='不相同'),
                  self.action(transaction_id=trade, action='sell'),
                  self.action(transaction_id=trade, symbol='OTHER')])
        self.assertFalse(ai_trade_ids(self.db))

    def test_reject_coincidental_trades_and_partial_aggregation(self):
        self.fill(source='manual')
        self.fill(source='limit_order')
        self.fill(note='引用 [AI] 入场')
        self.fill(note=None)
        self.fill(qty=6)
        self.fill(qty=4)
        self.log([self.action()])
        self.assertEqual(ai_trade_ids(self.db), set())

    def test_time_window_crosses_midnight(self):
        self.fill(at='2026-11-02 23:54:59')
        a = self.fill(at='2026-11-03 00:09:59')
        self.fill(at='2026-11-03 00:10:00')
        self.fill(at='bad timestamp')
        self.log([self.action()], at='2026-11-02T15:55:00+00:00')
        self.assertEqual(ai_trade_ids(self.db), {a})

    def test_invalid_logs_and_bad_action_do_not_drop_valid_sibling(self):
        a = self.fill()
        for raw in ('not json', '{}', 'null', None):
            self.log(raw)
        self.log([self.action()], at='not a timestamp')
        self.log([None, 3, {}, self.action(quantity=True), self.action(price=float('nan')),
                  self.action(transaction_id=True), self.action(transaction_id=None),
                  self.action(reason=['bad type']), self.action()])
        summary, ids = match_ai_trades(self.db)
        self.assertEqual(ids, {a})
        self.assertEqual(summary['malformed_logs'], 6)
        self.assertEqual(summary['unmatched_actions'], 9)
        json.dumps(summary, allow_nan=False)

    def test_legacy_optional_columns_and_missing_logs(self):
        a = self.fill(source=None)
        self.db.execute('DROP TABLE ai_trade_logs')
        self.db.execute('ALTER TABLE transactions RENAME TO old')
        self.db.execute('CREATE TABLE transactions AS SELECT id,type,symbol,qty,price,total,fee,note,created_at FROM old')
        self.assertEqual(ai_attribution(self.db)['unmatched_trades'], 1)
        self.db.execute('CREATE TABLE ai_trade_logs(triggered_at TEXT,status TEXT,actions_taken TEXT)')
        self.db.execute("INSERT INTO ai_trade_logs VALUES('2026-11-02 23:30:00','success',?)",
                        (json.dumps([self.action()]),))
        self.assertEqual(ai_trade_ids(self.db), {a})


if __name__ == '__main__':
    unittest.main()
