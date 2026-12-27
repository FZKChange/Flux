"""Twelve Data 美股日线与技术指标。账本使用未复权价格，技术分析单独按拆股调整。"""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import re
import sqlite3
import threading
import time

import requests

from database import get_db_conn
from features.market_hours import is_market_open, is_trading_day, now_et
from features.quote_rules import ET, is_fresh_quote

logger = logging.getLogger(__name__)
INPUT_VERSION = 'us-daily-v2'
TD_MIN_INTERVAL_SECONDS = 8.
_lock = threading.Lock()
_next_call = _retry_after = 0.
_call = threading.local()


def last_status():
    """调用线程最近一次请求的状态，不保留响应正文或凭证。"""
    return getattr(_call, 'status', None)


def last_fetched():
    return getattr(_call, 'fetched', None)


def _result(status, bars=None, fetched=None):
    _call.status, _call.fetched = status, fetched
    return bars or []


def td_symbol(symbol):
    return symbol.strip().upper().replace('-', '.') if isinstance(symbol, str) else ''


def _positive(value):
    if isinstance(value, bool):
        raise ValueError('invalid price')
    n = float(value)
    if not (0 < n < 1e50):
        raise ValueError('invalid price')
    return n


def _parse(data, symbol, today):
    meta = data.get('meta') or {}
    if (not isinstance(meta, dict) or meta.get('symbol') != symbol or meta.get('interval') != '1day'
            or meta.get('currency', 'USD') != 'USD'
            or meta.get('exchange_timezone', 'America/New_York') not in ('America/New_York', 'US/Eastern')):
        return []
    return _parse_bars(data.get('values'), today)


def _parse_bars(items, today, date_field='datetime'):
    if not isinstance(items, list):
        return []
    result = {}
    for item in items:
        if not isinstance(item, dict):
            return []
        day = date.fromisoformat(item[date_field])
        if day > today or not is_trading_day(day):
            continue
        prices = {field: _positive(item[field]) for field in ('open','high','low','close')}
        if (prices['low'] > min(prices['open'], prices['close'])
                or prices['high'] < max(prices['open'], prices['close'])):
            return []
        # 缺量不冒充零成交。日终核价不依赖成交量。
        try:
            vol = float(item['volume'])
            volume = int(vol) if vol.is_integer() and 0 < vol < 1e16 and not isinstance(item['volume'], bool) else None
        except (KeyError, TypeError, ValueError, OverflowError):
            volume = None
        bar = dict(date=day.isoformat(), volume=volume, **prices)
        if day in result and result[day] != bar:
            return []
        result[day] = bar
    return [result[d] for d in sorted(result)]


def _has_previous(bars, today):
    previous = _previous(today)
    return previous and any(b['date'] == previous.isoformat() for b in bars[-2:])


def _cached(symbol, size, now):
    try:
        with closing(get_db_conn()) as db:
            row = db.execute('SELECT fetched_at,payload FROM candle_cache WHERE symbol=?', (symbol,)).fetchone()
        if not row:
            return None
        stamp = datetime.fromisoformat(row[0])
        age = (now - stamp).total_seconds()
        ttl = 900 if is_market_open(now) else 3600
        if not (0 <= age < ttl) or stamp.astimezone(ET).date() != now.date():
            return None
        info = json.loads(row[1])
        # 升级前为未标注复权方式的数组，禁止跨版本或跨复权口径复用。
        if (not isinstance(info, dict) or info.get('version') != INPUT_VERSION
                or info.get('adjust') != 'splits' or info.get('requested', 0) < size):
            return None
        bars = _parse_bars(info['bars'], now.date(), 'date')
        if not _has_previous(bars, now.date()):
            return None
        return _result('cache', bars[-size:], stamp)
    except (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as exc:
        logger.warning('日线缓存不可读 %s', type(exc).__name__)
        return None


def _save(symbol, size, bars, stamp):
    info = dict(adjust='splits', version=INPUT_VERSION, requested=size, bars=bars)
    try:
        with closing(get_db_conn()) as db, db:
            db.execute("""INSERT INTO candle_cache(symbol,fetched_at,payload) VALUES(?,?,?)
                ON CONFLICT(symbol) DO UPDATE SET fetched_at=excluded.fetched_at,payload=excluded.payload""",
                       (symbol,stamp.isoformat(),json.dumps(info,allow_nan=False)))
    except sqlite3.Error as exc:
        logger.warning('日线缓存写入失败 %s', type(exc).__name__)


def get_daily(symbol, api_key, *, size=30, adjust='splits'):
    """升序 OHLCV。失败返回 [] 并更新 last_status()。不持数据库锁等待网络。"""
    global _next_call, _retry_after
    symbol = td_symbol(symbol)
    if not re.fullmatch(r'[A-Z][A-Z0-9]{0,11}(?:[.][A-Z0-9]{1,4})?', symbol):
        return _result('invalid_symbol')
    if type(size) is not int or not 1 <= size <= 5000 or adjust not in ('splits', 'none'):
        raise ValueError('invalid daily request')
    if not api_key:
        return _result('missing_key')
    technical = adjust == 'splits'
    if technical:
        hit = _cached(symbol, size, now_et())
        if hit:
            return hit
    # AI、股票详情、日终对账共用进程内节流。排队期间相同标的可能已被另一线程填入。
    with _lock:
        if technical:
            hit = _cached(symbol, size, now_et())
            if hit:
                return hit
        if _retry_after > time.monotonic():
            return _result('limited')
        wait = _next_call - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _next_call = time.monotonic() + TD_MIN_INTERVAL_SECONDS
        requested = max(size, 30) if technical else size
        params = dict(symbol=symbol, interval='1day', order='DESC', outputsize=requested, adjust=adjust)
        try:
            response = requests.get('https://api.twelvedata.com/time_series', params=params,
                                    headers={'Authorization': 'apikey ' + api_key},
                                    allow_redirects=False, timeout=(4, 12))
            if response.status_code == 429:
                _retry_after = time.monotonic() + 60
                return _result('limited')
            if response.status_code != 200:
                return _result('http_error')
            data = response.json()
            if not isinstance(data, dict):
                return _result('invalid_data')
            if str(data.get('code')) == '429':
                _retry_after = time.monotonic() + 60
                return _result('limited')
            if data.get('status') == 'error' or 'code' in data:
                return _result('api_error')
            stamp = now_et().astimezone(timezone.utc)
            today = stamp.astimezone(ET).date()
            bars = _parse(data, symbol, today)
        except requests.RequestException as exc:
            logger.warning('获取日线失败 %s', type(exc).__name__)
            return _result('network_error')
        except (ValueError, TypeError, KeyError, OverflowError):
            return _result('invalid_data')
        if not bars or (technical and not _has_previous(bars, today)):
            return _result('invalid_data')
        if technical:
            _save(symbol, requested, bars, stamp)
        return _result('ok', bars[-size:], stamp)


def _previous(day):
    for n in range(1, 12):
        previous = day - timedelta(days=n)
        if is_trading_day(previous):
            return previous
    return None


def indicators(candles, current_price=None, *, at=None, quote_ts=None, comparable_volume=False):
    """使用此前连续完整交易日 K 线和最多一个有效盘中价。报价无效时只保留历史参考。"""
    if not candles:
        return {}
    now = (at or now_et()).astimezone(ET)
    today = now.date()
    live = is_fresh_quote(current_price, quote_ts, now)
    # 盘中当日条可能仍在变化。只取早于当日的已完成日 K，不能吞掉昨天的收盘。
    today_bar = None
    if candles[-1]['date'] == today.isoformat():
        today_bar = candles[-1]
        candles = candles[:-1]
    completed = []
    expected = _previous(today)
    for bar in reversed(candles):
        if not expected or bar['date'] != expected.isoformat():
            break
        completed.append(bar)
        expected = _previous(expected)
    if not completed:
        return {}
    completed.reverse()
    values = [b['close'] for b in completed]
    if live:
        current_price = float(current_price)
        values.append(current_price)

    def ma(n):
        if len(values) >= n:
            return round(math.fsum(values[-n:]) / n, 2) or None

    def deviation(value):
        if live and value:
            return round((current_price / value - 1) * 100, 2)

    ma5, ma20 = ma(5), ma(20)
    trend = None
    if ma5 and len(values) >= 6:
        prev = round(math.fsum(values[-6:-1]) / 5, 2)
        trend = 'up' if ma5 > prev else ('down' if ma5 < prev else 'flat')
    volumes = [b.get('volume') for b in completed[-5:]]
    avg_volume = sum(volumes)/5 if len(volumes) == 5 and all(volumes) else None
    # Basic 当日成交量通常仅来自部分场所，历史量覆盖范围不同。除非确认口径相同，禁止计算量比。
    volume = today_bar.get('volume') if live and today_bar and comparable_volume else None
    ratio = round(volume/avg_volume, 2) if avg_volume and volume else None

    recent = []
    for i in range(max(0, len(completed)-5), len(completed)):
        bar = completed[i]
        prev = completed[i-1]['close'] if i else None
        change = round((bar['close']/prev-1)*100, 2) if prev else None
        recent.append(dict(bar, change_pct=change))
    chart = [{k: b.get(k) for k in ('date','close','volume')} for b in completed[-20:]]
    return dict(ma5=ma5, ma20=ma20, ma5_trend=trend,
                price_vs_ma5=deviation(ma5), price_vs_ma20=deviation(ma20),
                today_volume=volume, avg_vol_5d=avg_volume, vol_ratio=ratio, vol_ratio_5d=ratio,
                recent_5d=recent, chart_20d=chart, intraday=live,
                as_of=today.isoformat() if live else completed[-1]['date'],
                adjustment='splits', version=INPUT_VERSION)
