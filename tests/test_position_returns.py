"""持仓曲线回归测试。仅用内存库，所有金额、时间和行情均为测试值。"""

import sqlite3
import unittest
from unittest.mock import patch

from features.position_returns import position_history


class PositionReturnsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY, type TEXT, symbol TEXT, qty INTEGER,
                price REAL, total REAL, fee REAL, created_at TEXT
            );
            CREATE TABLE equity_snapshots (
                id INTEGER PRIMARY KEY, date TEXT UNIQUE, total_assets REAL,
                cash REAL, holding_val REAL, sp500_close REAL, net_deposits REAL,
                source TEXT, created_at TEXT
            );
        """)

    def trade(self, at, kind, total, *, qty=1, fee=0, symbol="ABC"):
        if kind == "deposit":
            symbol = "CASH"
        self.db.execute("""
            INSERT INTO transactions (type, symbol, qty, price, total, fee, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (kind, symbol, qty, total / qty, total, fee, at))

    def snapshot(self, day, at, cash, stocks, *, deposits=0, frozen=0, source="auto"):
        # day 为美东日期，at 和交易时间均为北京时间。
        self.db.execute("""
            INSERT INTO equity_snapshots
                (date, total_assets, cash, holding_val, net_deposits, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (day, cash + frozen + stocks, cash, stocks, deposits, source, at))

    def history(self, skipped=0):
        self.db.commit()
        self.db.execute("PRAGMA query_only = ON")
        rows, meta = position_history(self.db)
        self.assertEqual(meta["skipped_count"], skipped)
        return rows

    def check_point(self, point, index, pnl):
        self.assertAlmostEqual(point["position_index"], index)
        self.assertAlmostEqual(point["position_pnl"], pnl, places=2)

    def test_empty_database_has_no_artificial_points(self):
        self.assertEqual(self.history(), [])

    def test_cash_only_account_has_no_profit(self):
        self.trade("2026-07-06 22:00:00", "deposit", 50_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 150_000, 0, deposits=50_000)
        rows, _ = position_history(self.db)
        # 没有任何持仓时允许不画曲线，若返回估值点则必须保持零收益。
        for row in rows:
            self.check_point(row, 1, 0)

    def test_first_trade_before_first_snapshot_can_be_valued_live(self):
        # 冬季北京凌晨 00:30 仍是美东前一天。
        self.trade("2026-12-16 00:30:00", "buy", 1_000)
        rows, meta = position_history(self.db, live_holding=980, live_date="2026-12-15")
        self.assertEqual(meta["inception"], "2026-12-15")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["is_live"])
        self.check_point(rows[0], 0.98, -20)

    def test_deposit_after_close_does_not_fabricate_live_point(self):
        self.trade("2026-07-10 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-10", "2026-07-11 04:00:00", 99_000, 1_100)
        self.trade("2026-07-11 13:30:00", "deposit", 50_000)
        rows, _ = position_history(self.db, live_holding=1_100, live_date="2026-07-11")
        self.assertEqual([r["date"] for r in rows], ["2026-07-10"])
        self.check_point(rows[0], 1.1, 100)

    def test_close_after_manual_snapshot_realizes_pnl_in_live_point_only(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-06", "2026-07-06 23:30:00", 99_000, 980, source="manual")
        self.trade("2026-07-07 01:30:00", "sell", 1_100, fee=2)
        self.db.commit()
        self.db.execute("PRAGMA query_only = ON")
        rows, _ = position_history(self.db, live_holding=0, live_date="2026-07-06")
        first, second = rows
        self.check_point(first, 0.98, -20)
        self.assertTrue(second["is_live"])
        self.check_point(second, 1.098, 98)
        self.assertEqual(len(position_history(self.db)[0]), 1)

    def test_exit_then_deposit_and_idle_days_keep_realized_profit(self):
        self.trade("2026-07-06 22:00:00", "buy", 10_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 90_000, 10_500)
        self.trade("2026-07-07 22:00:00", "sell", 11_000)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 101_000, 0)
        self.trade("2026-07-08 22:00:00", "deposit", 50_000)
        self.snapshot("2026-07-08", "2026-07-09 04:00:00", 151_000, 0, deposits=50_000)
        self.snapshot("2026-07-09", "2026-07-10 04:00:00", 151_000, 0, deposits=50_000)
        rows = self.history()
        self.assertEqual(len(rows), 4)
        self.check_point(rows[0], 1.05, 500)
        for row in rows[1:]:
            self.check_point(row, 1.1, 1_000)

    def test_deposit_and_pending_cash_are_not_investment_flows(self):
        self.trade("2026-07-06 22:00:00", "buy", 10_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 85_000, 9_500, frozen=5_000)
        self.trade("2026-07-07 22:00:00", "deposit", 50_000)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 140_000, 9_500, deposits=50_000)
        rows = self.history()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.check_point(row, 0.95, -500)

    def test_deposit_immediately_invested_can_leave_identical_cash_balances(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 99_000, 1_100)
        self.trade("2026-07-07 22:00:00", "deposit", 2_000)
        self.trade("2026-07-07 22:10:00", "buy", 2_000)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 99_000, 3_100, deposits=2_000)
        first, second = self.history()
        self.check_point(first, 1.1, 100)
        self.check_point(second, 1.1, 100)

    def test_partial_sale_and_fees_use_gross_cost_and_net_proceeds(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000, qty=10, fee=2)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 98_998, 1_100)
        self.trade("2026-07-07 22:00:00", "sell", 480, qty=4, fee=1.50)
        self.trade("2026-07-07 23:00:00", "buy", 200, qty=2, fee=1)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 99_275.50, 880)
        first, second = self.history()
        self.check_point(first, 1_100 / 1_002, 98)
        self.check_point(second, (1_100 / 1_002) * (880 + 478.50) / (1_100 + 201), 155.50)

    def test_new_investment_after_full_exit_chains_two_distinct_periods(self):
        self.trade("2026-07-06 22:00:00", "buy", 10_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 90_000, 10_000)
        self.trade("2026-07-07 22:00:00", "sell", 11_000)
        self.trade("2026-07-07 22:30:00", "buy", 20_000, symbol="XYZ")
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 81_000, 19_000)
        self.check_point(self.history()[-1], 1.10 * 0.95, 0)

    def test_manual_snapshot_precedes_later_trade_on_same_et_day(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-06", "2026-07-06 23:30:00", 99_000, 980, source="manual")
        self.trade("2026-07-07 01:30:00", "buy", 2_000)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 97_000, 3_100)
        first, second = self.history()
        self.check_point(first, 0.98, -20)
        self.check_point(second, 0.98 * 3_100 / 2_980, 100)

    def test_cash_reconciles_old_manual_timestamp_after_close_update(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.trade("2026-07-07 01:30:00", "buy", 2_000)
        # 旧版收盘覆盖手动快照时更新现金、市值，却保留早先的创建时间。
        self.snapshot("2026-07-06", "2026-07-06 23:30:00", 97_000, 3_100)
        self.check_point(self.history()[0], 3_100 / 3_000, 100)

    def history_with_sample_repair(self, skipped=0):
        # This fixture belongs only to the synthetic ledger below.
        with patch('features.position_returns._FEE_REPAIR', '2025-05-07 14:00:00'), \
             patch('features.position_returns._REPAIRED_SELL_IDS', frozenset({9001})):
            return self.history(skipped)

    def test_retroactive_sale_fee_is_counted_once(self):
        self.trade("2025-05-05 22:00:00", "buy", 1_000, qty=10)
        self.trade("2025-05-06 22:00:00", "sell", 600, qty=5, fee=1.50)
        self.db.execute("UPDATE transactions SET id=9001 WHERE type='sell'")
        self.snapshot("2025-05-06", "2025-05-07 04:00:00", 99_600, 600)
        self.snapshot("2025-05-07", "2025-05-08 04:00:00", 99_598.50, 600)
        rows = self.history_with_sample_repair()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.check_point(row, 1.1985, 198.50)

    def test_unrelated_sale_fee_is_not_a_legacy_adjustment(self):
        self.trade("2025-05-05 22:00:00", "buy", 1_000, qty=10)
        self.trade("2025-05-06 22:00:00", "sell", 600, qty=5, fee=1.50)
        self.snapshot("2025-05-06", "2025-05-07 04:00:00", 99_600, 600)
        self.snapshot("2025-05-07", "2025-05-08 04:00:00", 99_598.50, 600)
        rows = self.history_with_sample_repair(skipped=1)
        self.assertEqual([r["date"] for r in rows], ["2025-05-07"])
        self.check_point(rows[0], 1.1985, 198.50)

    def test_duplicate_daily_snapshot_and_missing_day_do_not_create_points(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-06 10:30:00", "2026-07-06 22:30:00", 99_000, 950,
                      source="manual")
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 99_000, 1_100)
        self.trade("2026-07-07 23:00:00", "buy", 1_000)
        self.snapshot("2026-07-08", "2026-07-09 04:00:00", 98_000, 2_250)
        rows, _ = position_history(self.db)
        self.assertEqual([r["date"] for r in rows], ["2026-07-06", "2026-07-08"])
        self.check_point(rows[0], 1.1, 100)
        self.check_point(rows[1], 1.1 * 2_250 / 2_100, 250)

    def test_unreconciled_point_is_skipped_without_losing_intervening_trades(self):
        self.trade("2026-07-06 22:00:00", "buy", 1_000)
        self.snapshot("2026-07-06", "2026-07-07 04:00:00", 99_000, 1_100)
        self.trade("2026-07-07 22:00:00", "buy", 2_000)
        self.snapshot("2026-07-07", "2026-07-08 04:00:00", 93_456, 99_999)
        self.snapshot("2026-07-08", "2026-07-09 04:00:00", 97_000, 3_200)
        rows = self.history(skipped=1)
        self.assertEqual([r["date"] for r in rows], ["2026-07-06", "2026-07-08"])
        self.check_point(rows[-1], 1.1 * 3_200 / 3_100, 200)


if __name__ == "__main__":
    unittest.main()
