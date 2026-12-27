"""日 K、指标和详情页的离线回归。只用临时数据库和模拟行情。"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask
import requests

import database
from features import auto_trader as ai, market_bars as bars, stock_detail as detail
from features.experiment_inputs import validate_buy
from features.market_hours import is_trading_day
from features.quote_rules import ET

NOW = datetime(2026, 12, 28, 10, 30, tzinfo=ET)
STAMP = int(NOW.timestamp()) - 4


def series():
    dates = []
    day = NOW.date()
    while len(dates) < 20:
        day -= timedelta(days=1)
        if is_trading_day(day):
            dates.append(day.isoformat())
    closes = [80]*14 + [100, 110, 111, 109, 110, 102]
    return [dict(date=d,open=c,close=c,high=c+1,low=c-1,volume=100)
            for d,c in zip(reversed(dates),closes)]


def payload():
    rows = series()
    rows[0]['close'] = 80.123456
    return dict(meta=dict(symbol='BRK.B',interval='1day',currency='USD',exchange_timezone='America/New_York'),
                values=[dict(datetime=b['date'],**b) for b in reversed(rows)])


class DailyChecks(unittest.TestCase):
    def test_preserve_last_completed_bar_and_correct_ma_trend(self):
        candles = series()
        a = ai._calc_indicators(candles,105,at=NOW,quote_ts=STAMP)
        self.assertEqual(a,detail._calc_tech(candles,105,at=NOW,quote_ts=STAMP))
        self.assertEqual((a['ma5'],a['ma20'],a['ma5_trend']),(107.4,89.35,'down'))
        self.assertEqual(candles,series())
        self.assertEqual(a['recent_5d'][-1]['date'],'2026-12-24')
        self.assertEqual(a['recent_5d'][-1]['close'],102)
        self.assertIsNone(a['vol_ratio'])
        self.assertIsNone(a['today_volume'])
        self.assertEqual(a['as_of'],'2026-12-28')
        self.assertTrue(a['intraday'])

    def test_incomplete_same_day_once_and_prior_volume_only(self):
        candles = series()+[dict(date='2026-12-28',open=109,close=101,high=110,low=100,volume=200)]
        a = bars.indicators(candles,105,at=NOW,quote_ts=STAMP)
        self.assertEqual(a['ma5'],107.4)
        self.assertIsNone(a['vol_ratio_5d'])
        comparable = bars.indicators(candles,105,at=NOW,quote_ts=STAMP,comparable_volume=True)
        self.assertEqual(comparable['vol_ratio_5d'],2.)
        self.assertEqual(comparable['vol_ratio'],2.)
        self.assertEqual(comparable['avg_vol_5d'],100)
        candles[-4]['volume'] = None
        self.assertIsNone(bars.indicators(candles,105,at=NOW,quote_ts=STAMP,comparable_volume=True)['vol_ratio'])

    def test_missing_price_or_bad_timestamp_never_inserted(self):
        for price,ts in [(0,STAMP),(None,STAMP),(105,STAMP-901),(105,None),(105,STAMP+5)]:
            a = detail._calc_tech(series(),price,at=NOW,quote_ts=ts)
            self.assertEqual(a['ma5'],108.4)
            self.assertIsNone(a['price_vs_ma20'])
            self.assertFalse(a['intraday'])
            self.assertEqual(a['as_of'],'2026-12-24')

    def test_missing_sessions_do_not_bridge_gaps(self):
        self.assertEqual(bars.indicators(series()[:-1],105,at=NOW,quote_ts=STAMP),{})
        candles = series()
        del candles[-6]
        a = bars.indicators(candles,105,at=NOW,quote_ts=STAMP)
        self.assertEqual(a['ma5'],107.4)
        self.assertIsNone(a['ma20'])


class DailyFeed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.patch(database,'DB_PATH',str(Path(temp.name)/'quotes.db'))
        with closing(database.get_db_conn()) as db:
            db.executescript("""
                CREATE TABLE candle_cache(symbol TEXT PRIMARY KEY,fetched_at TEXT,payload TEXT);
                CREATE TABLE prices(symbol TEXT PRIMARY KEY,price REAL,quote_ts INTEGER,updated_at TEXT,company_name TEXT);
                CREATE TABLE holdings(symbol TEXT,qty INTEGER,avg_cost REAL);
                CREATE TABLE watchlist(symbol TEXT);
                CREATE TABLE account(id INTEGER,cash REAL);
                CREATE TABLE pending_orders(status TEXT,frozen_cash REAL);
                INSERT INTO account VALUES(1,10000);
            """)
        self.patch(bars,'_next_call',0.)
        self.patch(bars,'_retry_after',0.)
        self.wait = self.patch(bars.time,'sleep',Mock())
        self.patch(bars,'now_et',lambda:NOW)
        self.patch(detail,'now_et',lambda:NOW)
        self.http = self.patch(requests,'get',Mock(return_value=Mock(status_code=200)))
        self.http.return_value.json.return_value = payload()

    def patch(self,obj,field,value):
        p = patch.object(obj,field,value)
        self.addCleanup(p.stop)
        return p.start()

    def test_cache_shared_with_detail_but_raw_separate_and_unrounded(self):
        first = ai._fetch_candles('BRK-B',None,td_key='fake')
        self.assertEqual(bars.last_status(),'ok')
        self.assertEqual(first[0]['close'],80.123456)
        self.assertEqual(first,detail._fetch_candles('BRK.B','fake'))
        self.assertEqual(bars.last_status(),'cache')
        self.assertEqual(self.http.call_count,1)
        self.assertFalse('apikey' in self.http.call_args.kwargs['params'])
        raw = bars.get_daily('BRK-B','fake',size=210,adjust='none')
        self.assertEqual(raw[0]['close'],80.123456)
        self.assertEqual(self.http.call_count,2)
        self.assertGreater(self.wait.call_args.args[0],7)
        self.assertEqual(self.http.call_args.kwargs['params']['adjust'],'none')
        self.assertEqual(self.http.call_args.kwargs['params']['outputsize'],210)
        self.assertEqual(detail._fetch_candles('BRK.B','fake'),first)
        self.assertEqual(bars.last_status(),'cache')

    def test_error_responses_and_bad_symbols_cannot_fill_cache(self):
        self.assertEqual(bars.get_daily('ABC,DEF','fake'),[])
        self.assertEqual(bars.last_status(),'invalid_symbol')
        self.http.assert_not_called()
        for data in (dict(status='error',code=400),dict(meta={'symbol':'MSFT'}),{},None):
            self.http.return_value.json.return_value = data
            self.assertEqual(bars.get_daily('BRK-B','fake'),[])
        self.http.return_value.json.return_value = dict(status='error',code=429)
        self.assertFalse(bars.get_daily('BRK.B','fake'))
        self.assertEqual(bars.last_status(),'limited')
        self.assertFalse(bars.get_daily('BRK.B','fake'))
        self.assertEqual(self.http.call_count,5)

    def test_holiday_and_change_in_adjustment_do_not_corrupt_data(self):
        source = payload()
        source['values'].insert(0,dict(datetime='2026-12-25'))
        self.http.return_value.json.return_value = source
        self.assertEqual(len(bars.get_daily('BRK.B','fake',adjust='none')),20)
        source['values'][1]['high'] = 1
        self.assertEqual(bars.get_daily('BRK.B','fake',adjust='none'),[])
        self.assertEqual(bars.last_status(),'invalid_data')
        with self.assertRaises(ValueError):
            bars.get_daily('BRK.B','fake',adjust='dividends')

    def test_no_secret_in_errors(self):
        self.http.side_effect = requests.Timeout('test-secret')
        with self.assertLogs('features',level='WARNING') as log:
            self.assertFalse(bars.get_daily('BRK-B','test-secret'))
            self.assertEqual(detail._overview_result('BRK-B','test-secret'),({},'network_error'))
        self.assertNotIn('test-secret',str(log.output))

    def test_bad_cache_and_missing_latest_completed_bar(self):
        broken = dict(version=bars.INPUT_VERSION,adjust='splits',requested=30,bars=[None])
        with closing(database.get_db_conn()) as db, db:
            db.execute("INSERT INTO candle_cache VALUES(?,?,?)",('BRK.B',NOW.isoformat(),json.dumps(broken)))
        source = payload()
        source['values'].pop(0)
        self.http.return_value.json.return_value = source
        self.assertFalse(bars.get_daily('BRK-B','fake'))
        self.assertEqual(bars.last_status(),'invalid_data')
        self.assertEqual(len(bars.get_daily('BRK-B','fake',adjust='none')),19)
        self.http.return_value.json.return_value = payload()
        self.assertEqual(len(bars.get_daily('BRK-B','fake')),20)
        self.assertEqual(self.http.call_count,3)

    def test_av_notice_is_not_assumed_quota(self):
        for body,status in [({'Information':'try again'},'notice'),({'Note':'Rate limit reached'},'limited'),
                            ({},'invalid_data'),({'Name':'Other','Symbol':'X'},'invalid_data')]:
            self.http.return_value.json.return_value=body
            self.assertEqual(detail._overview_result('ABC','fake')[1],status)

    def test_price_reread_with_cached_candles(self):
        app=Flask(__name__)
        app.register_blueprint(detail.stock_detail_bp)
        app.config['TD_API_KEY']='fake'
        client=app.test_client()
        path='/api/stock/detail/BRK-B'
        first=client.get(path).get_json()
        self.assertIsNone(first['current_price'])
        self.assertIsNone(first['tech']['price_vs_ma20'])
        self.assertEqual(first['cached_at'],'2026-12-28 23:30:00')
        self.assertEqual(first['av_status'],'missing_key')
        self.assertFalse(first['av_limited'])
        with closing(database.get_db_conn()) as db, db:
            db.execute("INSERT INTO prices(symbol,price,quote_ts) VALUES('BRK-B',105,?)",(STAMP,))
        second=client.get(path).get_json()
        self.assertEqual(second['td_status'],'cache')
        self.assertEqual(second['tech']['ma5'],107.4)
        self.assertEqual(second['quote_ts'],STAMP)
        self.assertEqual(self.http.call_count,1)

    def test_ai_bars_first_and_newer_quote_wins(self):
        with closing(database.get_db_conn()) as db, db:
            db.execute("INSERT INTO holdings VALUES('BRK-B',1,100)")
            db.execute("INSERT INTO prices(symbol,price,quote_ts) VALUES('BRK-B',105,?)",(STAMP,))
            db.execute("INSERT INTO watchlist VALUES('MAN')")
        calls=[]
        self.patch(ai,'_fetch_candles',lambda sym,*args,**kwargs:calls.append('bars') or series())
        self.patch(ai,'_request_quote',lambda sym,key:calls.append('price') or dict(c=110,t=STAMP-3,pc=95))
        self.patch(ai,'_now_bj',lambda:NOW.astimezone(ai.BEIJING_TZ))
        self.patch(ai,'_curve_payload',lambda db:dict(summary=dict(position_return_pct=1.,position_pnl=5.,max_drawdown_pct=0.)))
        for name,ret in [('get_position_snapshots',{}),('get_recent_trades_summary',''),('get_portfolio_stats',''),('_cooldown_list',[])]:
            self.patch(ai,name,Mock(return_value=ret))
        snapshot=ai._get_market_snapshot('fake')
        self.assertEqual(calls,['bars','bars','price','price'])
        self.assertEqual(snapshot['market_data_version'],bars.INPUT_VERSION)
        self.assertEqual(snapshot['prices']['BRK-B']['current'],105.)
        self.assertIsNone(snapshot['prices']['BRK-B']['prev_close'])
        self.assertEqual(snapshot['holdings'][0]['indicators']['ma5'],107.4)
        self.assertEqual(snapshot['holdings'][0]['current_price'],105.)
        self.assertIsNone(validate_buy(snapshot,'BRK-B','2026-12-28 23:32:00'))
        json.dumps(snapshot,allow_nan=False)
        with patch.object(ai,'_now_bj',return_value=NOW.replace(hour=18).astimezone(ai.BEIJING_TZ)):
            closed=ai._get_market_snapshot('fake')
            self.assertEqual(closed['prices'],{})
            self.assertIsNone(closed['watchlist'][0]['current'])
            self.assertFalse(closed['watchlist'][0]['indicators']['intraday'])


if __name__=='__main__':
    unittest.main()
