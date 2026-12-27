"""Calendar boundaries, drawdown recovery, health filtering and same-view accounting."""
from datetime import date, datetime, timezone
from io import BytesIO
import json
import sqlite3
import unittest
from unittest.mock import patch, Mock
import ast
from pathlib import Path
from flask import Flask, g
from features.equity_curve import equity_curve_bp
from features.performance import monthly_history, risk_history, health_summary


def point(day, index, spy=None, **kwargs):
    return dict(date=day, position_index=index, position_pnl=100*(index-1), spy_close=spy, **kwargs)


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.base = point('2026-10-12', 1, is_baseline=True)
        self.oct = point('2026-10-30', 1.2, 200)
        self.nov = point('2026-11-30', 1.08, 210)
        self.dec = point('2026-12-24', 1.188, 210, source='manual')
        self.points = [self.base,self.oct,self.nov,self.dec]
        self.today = date(2026,12,26)

    def test_period_basis_not_difference_of_percentages(self):
        oct_, nov, dec = monthly_history(self.points, self.today)
        self.assertEqual((oct_['return_pct'],oct_['spy_pct']),(20,None))
        self.assertEqual((nov['return_pct'],nov['spy_pct'],nov['excess_pp'],nov['pnl']),(-10,5,-15,-12))
        self.assertTrue(dec['partial'] and dec['manual'])
        self.assertEqual((dec['return_pct'],dec['pnl'],dec['spy_pct']),(10,10.8,0))

    def test_missing_boundary_cannot_smear_next_month(self):
        oct_, nov, dec = monthly_history([self.base,self.oct,point('2026-11-27',1.1),self.dec],self.today)
        self.assertIsNone(nov['return_pct'])
        self.assertIsNone(dec['pnl'])
        self.assertEqual(oct_['end'],'2026-10-30')

    def test_live_and_nontrading_date_not_used_for_monthly(self):
        rows=self.points+[point('2026-12-25',2),point('2026-12-26',1.5,is_live=True)]
        self.assertEqual(monthly_history(rows,self.today), monthly_history(self.points,self.today))
        self.assertEqual(risk_history(rows)['current_pct'],-25)

    def test_year_change_and_missing_spy(self):
        rows=self.points+[point('2026-12-31',1.1),point('2027-01-04',1.21,200)]
        jan=monthly_history(rows,date(2027,1,4))[-1]
        self.assertEqual(jan['return_pct'],10)
        self.assertIsNone(jan['excess_pp'])
        self.assertEqual(jan['start'],'2026-12-31')

    def test_recovered_and_second_shallower_drawdown(self):
        r=risk_history(self.points+[point('2026-12-28',1.2),point('2026-12-30',1.15)])
        self.assertEqual((r['peak'],r['trough'],r['recovery_days']),('2026-10-30','2026-11-30',28))
        self.assertEqual((r['current_pct'],r['worst_pct']),(-4.17,-10))

    def test_new_worst_replaces_previous_recovery(self):
        r=risk_history(self.points+[point('2026-12-28',1.25),point('2026-12-29',1)])
        self.assertIsNone(r['recovered'])
        self.assertEqual(r['worst_pct'],-20)

    def test_no_drawdown_empty_and_same_day(self):
        self.assertIsNone(risk_history([])['current_pct'])
        self.assertFalse(monthly_history([],self.today))
        self.assertIsNone(risk_history(self.points[:2])['trough'])
        r=risk_history([self.base,point(self.base['date'],.95),point(self.base['date'],1)])
        self.assertEqual((r['worst_pct'],r['recovery_days']),(-5,0))

    def test_health_age_unknown_fields_and_invalid_input(self):
        now=datetime(2026,12,25,3,tzinfo=timezone.utc)
        def read(**kw):
            path=Mock()
            path.open.return_value=BytesIO(json.dumps(kw).encode())
            return health_summary(path,now=now)
        base=dict(checked_at='2026-12-25T00:00:00+00:00',version=1,private='hidden')
        status=read(**base,issues=['renewal'])
        self.assertEqual(status['issues'],['renewal','stale'])
        self.assertNotIn('private',status)
        for row in (dict(issues=['unexpected'],**base),dict(),dict(version=1,checked_at=None)):
            self.assertEqual(read(**row)['issues'],['unavailable'])

    def test_health_is_admin_only(self):
        from flask import jsonify
        source = Path(__file__).resolve().parents[1] / 'app.py'
        func, = [n for n in ast.parse(source.read_text(encoding='utf-8')).body
                 if isinstance(n, ast.FunctionDef) and n.name == 'api_whoami']
        app = Flask(__name__)
        role = Mock(return_value='viewer')
        scope = dict(app=app, jsonify=jsonify, _current_role=role,
                     _current_user=lambda: 'test', _login_enabled=lambda: True)
        exec(compile(ast.Module(body=[func], type_ignores=[]), 'app.py', 'exec'), scope)
        client = app.test_client()
        with patch('features.performance.health_summary',return_value={'issues':['disk']}) as probe:
            self.assertNotIn('health',client.get('/api/whoami').get_json())
            probe.assert_not_called()
            role.return_value = 'admin'
            response = client.get('/api/whoami')
            self.assertTrue(response.cache_control.no_store)
            self.assertEqual(response.get_json()['health']['issues'], ['disk'])

    def test_endpoint_read_only_and_deposit_invariance(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        db.executescript("""
            CREATE TABLE holdings(symbol TEXT,qty INTEGER,avg_cost REAL);
            CREATE TABLE prices(symbol TEXT,price REAL);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,type TEXT,symbol TEXT,qty INTEGER,
                         price REAL,total REAL,fee REAL,created_at TEXT);
            CREATE TABLE equity_snapshots(id INTEGER PRIMARY KEY,date TEXT,total_assets REAL,
                         holding_val REAL,sp500_close REAL,created_at TEXT,source TEXT);
            INSERT INTO transactions VALUES(1,'deposit','CASH',0,0,50000,0,'2026-10-10 20:00:00');
        """)
        app=Flask(__name__)
        app.register_blueprint(equity_curve_bp)
        @app.before_request
        def bind():
            g.db=db
        with patch('features.equity_curve.now_et',return_value=datetime(2026,12,26)):
            client=app.test_client()
            def get():
                r=client.get('/api/equity/performance')
                self.assertEqual(r.status_code,200)
                self.assertIn('no-store',r.headers['Cache-Control'])
                return r.get_json()
            self.assertEqual(get()['months'],[])
            db.executescript("""
                INSERT INTO holdings VALUES('A',1,100);
                INSERT INTO prices VALUES('A',110);
                INSERT INTO transactions VALUES(2,'buy','A',1,100,100,0,'2026-10-12 22:30:00');
                INSERT INTO equity_snapshots VALUES(1,'2026-10-30',150020,120,200,'2026-10-31 04:00:00','auto');
                INSERT INTO equity_snapshots VALUES(2,'2026-11-30',150008,108,210,'2026-12-01 05:00:00','auto');
                PRAGMA query_only=ON;
            """)
            got=get()
            self.assertEqual(got['unstamped'], 1)
            self.assertEqual(got['archived'], dict(date='2026-11-30', pnl=8, return_pct=8))
            self.assertEqual(got['trades']['pnl'],10)
            self.assertEqual(got['months'][1]['excess_pp'],-15)
            self.assertEqual(got['risk']['worst_pct'],-10)
            self.assertNotIn('sales',got['trades'])
            db.executescript("""
                PRAGMA query_only=OFF;
                DELETE FROM transactions WHERE type='deposit';
                UPDATE equity_snapshots SET total_assets=total_assets-50000;
                PRAGMA query_only=ON;
            """)
            self.assertEqual(get(),got)
