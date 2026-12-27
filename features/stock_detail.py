"""股票详情。Twelve Data 日线与 AI 共用，Alpha Vantage 基本面缓存一天。"""
from contextlib import closing
import json
import logging
import math
import sqlite3
import time

import requests
from flask import Blueprint, jsonify, current_app

from database import get_db_conn
from features import market_bars
from features.market_hours import TZ_CN, now_et
from features.quote_rules import is_fresh_quote

logger = logging.getLogger(__name__)
stock_detail_bp = Blueprint('stock_detail', __name__)
TTL_OVERVIEW = 86400


def _init_overview_cache_db():
    with closing(get_db_conn()) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS stock_overview_cache (
            symbol TEXT PRIMARY KEY, data_json TEXT NOT NULL, cached_at REAL NOT NULL
        )''')


def _get_overview(sym: str) -> dict | None:
    try:
        with closing(get_db_conn()) as db:
            row = db.execute('SELECT data_json,cached_at FROM stock_overview_cache WHERE symbol=?',
                             (sym,)).fetchone()
        if row and 0 <= time.time() - row[1] < TTL_OVERVIEW:
            obj = json.loads(row[0])
            if isinstance(obj, dict) and obj.get('name'):
                json.dumps(obj, allow_nan=False)
                return obj
    except (sqlite3.Error, TypeError, ValueError) as exc:
        logger.warning('基本面缓存不可读 %s', type(exc).__name__)
    return None


def _set_overview(sym: str, data: dict):
    if not data or not data.get('name'):
        return
    try:
        with closing(get_db_conn()) as db, db:
            db.execute('INSERT OR REPLACE INTO stock_overview_cache (symbol,data_json,cached_at) VALUES(?,?,?)',
                       (sym, json.dumps(data, ensure_ascii=False, allow_nan=False), time.time()))
    except (sqlite3.Error, TypeError, ValueError) as exc:
        logger.warning('基本面缓存写入失败 %s', type(exc).__name__)


def _fetch_candles(sym: str, td_key: str, days: int = 30) -> list[dict]:
    return market_bars.get_daily(sym, td_key, size=days)


def _overview_result(sym: str, av_key: str):
    if not av_key:
        return {}, 'missing_key'
    try:
        resp = requests.get('https://www.alphavantage.co/query',
                            params={'function': 'OVERVIEW', 'symbol': sym, 'apikey': av_key},
                            timeout=(4, 12), allow_redirects=False)
        if resp.status_code == 429:
            return {}, 'limited'
        if resp.status_code != 200:
            return {}, 'http_error'
        data = resp.json()
    except requests.RequestException as exc:
        # 异常正文可能包含带 apikey 的 URL。
        logger.warning('基本面请求失败 %s', type(exc).__name__)
        return {}, 'network_error'
    except ValueError:
        return {}, 'invalid_data'
    if not isinstance(data, dict):
        return {}, 'invalid_data'
    note = str(data.get('Note') or data.get('Information') or '').lower()
    if note:
        limited = any(word in note for word in ('rate limit', 'requests per day', 'call frequency'))
        return {}, 'limited' if limited else 'notice'
    if (market_bars.td_symbol(data.get('Symbol')) != market_bars.td_symbol(sym)
            or not isinstance(data.get('Name'), str) or not data['Name'].strip()):
        return {}, 'invalid_data'

    def number(key):
        value = data.get(key)
        try:
            f = float(value)
            return round(f, 4) if not isinstance(value, bool) and math.isfinite(f) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def text(key):
        return data[key] if isinstance(data.get(key), str) else ''

    return {
        'name': text('Name'), 'sector': text('Sector'), 'industry': text('Industry'),
        'market_cap': number('MarketCapitalization'), 'pe_ratio': number('PERatio'),
        'eps': number('EPS'), 'dividend_yield': number('DividendYield'),
        'week52_high': number('52WeekHigh'), 'week52_low': number('52WeekLow'),
        'beta': number('Beta'), 'profit_margin': number('ProfitMargin'),
        'analyst_target': number('AnalystTargetPrice'), 'description': text('Description')[:200],
    }, 'ok'


def _fetch_overview_av(sym: str, av_key: str) -> dict:
    return _overview_result(sym, av_key)[0]


def _calc_tech(candles: list[dict], current_price: float | None, *, at=None, quote_ts=None) -> dict:
    return market_bars.indicators(candles, current_price, at=at or now_et(), quote_ts=quote_ts)


def _quote(sym, now):
    with closing(get_db_conn()) as db:
        row = db.execute('SELECT price,quote_ts FROM prices WHERE symbol=?', (sym,)).fetchone()
    if row and is_fresh_quote(row[0], row[1], now):
        return float(row[0]), int(row[1])
    return None, None


def _get_current_price(sym: str) -> float | None:
    return _quote(sym, now_et())[0]


def _ensure_db():
    _init_overview_cache_db()


@stock_detail_bp.route('/api/stock/overview/clear/<symbol>', methods=['POST'])
def clear_overview_cache(symbol):
    _ensure_db()
    sym = symbol.upper().strip()
    with closing(get_db_conn()) as db, db:
        db.execute('DELETE FROM stock_overview_cache WHERE symbol=?', (sym,))
    return jsonify({'ok': True, 'message': f'{sym} 基本面缓存已清除'})


@stock_detail_bp.route('/api/stock/overview/clear', methods=['POST'])
def clear_all_overview_cache():
    _ensure_db()
    with closing(get_db_conn()) as db, db:
        count = db.execute('DELETE FROM stock_overview_cache').rowcount
    return jsonify({'ok': True, 'message': f'已清除 {count} 条基本面缓存'})


@stock_detail_bp.route('/api/stock/detail/<symbol>')
def get_stock_detail(symbol):
    _ensure_db()
    sym = symbol.upper().strip()
    td_key = current_app.config.get('TD_API_KEY')
    av_key = current_app.config.get('AV_API_KEY')
    candles = _fetch_candles(sym, td_key)
    fetched = market_bars.last_fetched()
    td_status = market_bars.last_status()
    if td_status == 'invalid_symbol':
        return jsonify(error='股票代码无效'), 400

    overview = _get_overview(sym)
    av_status = 'cache'
    if not overview:
        overview, av_status = _overview_result(sym, av_key)
        _set_overview(sym, overview)

    # 网络等待结束后重读报价。每次重新计算，避免新股价搭配旧缓存指标。
    now = now_et()
    current_price, epoch = _quote(sym, now)
    tech = _calc_tech(candles, current_price, at=now, quote_ts=epoch)
    latest = tech['recent_5d'][-1] if tech.get('recent_5d') else {}
    result = {
        'symbol': sym, 'current_price': current_price, 'quote_ts': epoch,
        'reference_close': latest.get('close'), 'reference_day': latest.get('date'),
        'overview': overview, 'tech': tech,
        'cached_at': fetched.astimezone(TZ_CN).strftime('%Y-%m-%d %H:%M:%S') if fetched else None,
        'av_limited': av_status == 'limited', 'av_status': av_status, 'td_status': td_status,
        'cache_info': {'tech_cached': td_status == 'cache', 'overview_cached': av_status == 'cache'},
    }
    return jsonify(result), 200, {'Cache-Control': 'private, no-store'}
