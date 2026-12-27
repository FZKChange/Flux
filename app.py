"""Flux · 本地美股模拟交易与组合分析。直接运行时仅监听回环地址。"""

import os
import json
import math
import re
import threading
import time
import random
import logging
from datetime import datetime, timedelta
from flask import (Flask, jsonify, request, render_template, g,
                   session, redirect, url_for)

import requests as _requests

# ── 数据库：统一从 database.py 导入，不再在本文件重复定义 ──────────────────────────
from database import DB_PATH, get_db, get_db_conn

# ── 新功能模块 ──────────────────────────────────────────────────────────────────
from features.market_hours import market_hours_bp, is_market_open, now_et
from features import account_ops, quote_rules
from features.equity_curve  import equity_curve_bp, init_equity_curve, live_position_metrics
from features.limit_orders  import limit_orders_bp, init_limit_orders, scan_pending_orders
from features.auto_trader   import auto_trader_bp, init_auto_trader_db, start_auto_trader_scheduler
from features.stock_detail  import stock_detail_bp
from features.trade_fees    import calc_fees
from features.weekly_report import init_weekly_report, weekly_report_bp
from features.human_insights import human_insights_bp, init_human_insights_table
from features.trade_frequency import (trade_frequency_bp, init_tables as init_trade_frequency,
                                      can_trade, record_trade)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
INITIAL_CASH = 100_000.0
UPDATE_INTERVAL_SECONDS = 300

# ── 注册 Blueprint ──────────────────────────────────────────────────────────────
app.register_blueprint(market_hours_bp)
app.register_blueprint(equity_curve_bp)
app.register_blueprint(limit_orders_bp)
app.register_blueprint(auto_trader_bp)
app.register_blueprint(stock_detail_bp)
app.register_blueprint(human_insights_bp)
app.register_blueprint(weekly_report_bp)
app.register_blueprint(trade_frequency_bp)


# ─── 数据库 ────────────────────────────────────────────────────────────────────
# get_db() / DB_PATH 已经在文件顶部从 database.py 导入，这里不再重复定义。
# 各路由里 `db = get_db()` 的写法完全不用改，行为跟以前一样
# （还是基于 Flask 的 g 对象、每个请求一个连接），只是连接来源统一了。

@app.teardown_appcontext
def close_db(e=None):
    db = g.pop('db', None)
    if db: db.close()


def init_db():
    db = get_db_conn()
    try:
        fresh_db = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watchlist'").fetchone()
        db.executescript('''
            CREATE TABLE IF NOT EXISTS account (
                id      INTEGER PRIMARY KEY CHECK (id = 1),
                cash    REAL NOT NULL DEFAULT 100000.0
            );

            CREATE TABLE IF NOT EXISTS holdings (
                symbol      TEXT PRIMARY KEY,
                qty         INTEGER NOT NULL DEFAULT 0,
                avg_cost    REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT NOT NULL,
                symbol      TEXT NOT NULL,
                qty         INTEGER NOT NULL,
                price       REAL NOT NULL,
                total       REAL NOT NULL,
                fee         REAL NOT NULL DEFAULT 0.0,
                note        TEXT,
                created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS watchlist (
                symbol      TEXT PRIMARY KEY,
                added_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS prices (
                symbol          TEXT PRIMARY KEY,
                price           REAL,
                prev_close      REAL,
                company_name    TEXT,
                market_cap      REAL,
                pe_ratio        REAL,
                day_high        REAL,
                day_low         REAL,
                volume          INTEGER,
                updated_at      TEXT
            );

            INSERT OR IGNORE INTO account (id, cash) VALUES (1, 100000.0);
        ''')

        # 旧缓存没有行情源时间，保留展示，刷新之前不参与模拟成交。
        if 'quote_ts' not in {r[1] for r in db.execute('PRAGMA table_info(prices)')}:
            db.execute('ALTER TABLE prices ADD COLUMN quote_ts INTEGER')
        account_ops.init_account_ops(db)
        if 'fee' not in {r[1] for r in db.execute('PRAGMA table_info(transactions)')}:
            db.execute('ALTER TABLE transactions ADD COLUMN fee REAL NOT NULL DEFAULT 0.0')
            logger.info('数据库迁移：transactions.fee 列已添加')

        # 添加默认自选股
        defaults = ['SPY', 'QQQ']
        if fresh_db:
            for sym in defaults:
                db.execute('INSERT OR IGNORE INTO watchlist (symbol) VALUES (?)', (sym,))
        db.commit()
    finally:
        db.close()
    logger.info('数据库初始化完成')


# 仅从进程环境取值，未配置管理员时使用独立的本地只读演示库。
def _key(name: str, default: str = '') -> str:
    return os.environ.get(name, default)


import hmac as _hmac
import secrets as _secrets
from datetime import timedelta as _timedelta

WEB_USERNAME    = _key('WEB_USERNAME')
WEB_PASSWORD    = _key('WEB_PASSWORD')
VIEWER_USERNAME = _key('VIEWER_USERNAME')
VIEWER_PASSWORD = _key('VIEWER_PASSWORD')

if bool(WEB_USERNAME) != bool(WEB_PASSWORD):
    raise RuntimeError('请同时设置 WEB_USERNAME 和 WEB_PASSWORD')
if bool(VIEWER_USERNAME) != bool(VIEWER_PASSWORD) or (VIEWER_USERNAME and not WEB_USERNAME):
    raise RuntimeError('启用只读账户前请先配置管理员，并同时设置 VIEWER_USERNAME 和 VIEWER_PASSWORD')
if VIEWER_USERNAME and VIEWER_USERNAME == WEB_USERNAME:
    raise RuntimeError('管理员与只读账户需要使用不同的登录名')

FINNHUB_BASE = 'https://finnhub.io/api/v1'
FINNHUB_API_KEY = _key('FINNHUB_API_KEY') if WEB_USERNAME else ''
AV_API_KEY = _key('AV_API_KEY') if WEB_USERNAME else ''
TD_API_KEY = _key('TD_API_KEY') if WEB_USERNAME else ''
DEEPSEEK_API_KEY = (_key('DEEPSEEK_API_KEY')
                    if FINNHUB_API_KEY and _key('FLUX_ENABLE_AI') == '1' else '')
app.config.update(
    AI_ENABLED=bool(DEEPSEEK_API_KEY),
    NOTES_ENABLED=bool(DEEPSEEK_API_KEY and _key('FLUX_INCLUDE_NOTES') == '1'),
    FINNHUB_API_KEY=FINNHUB_API_KEY,
    AV_API_KEY=AV_API_KEY,
    TD_API_KEY=TD_API_KEY,
    DEEPSEEK_API_KEY=DEEPSEEK_API_KEY,
)
# 写操作方法：只读账号访问这些方法一律拒绝
_WRITE_METHODS = {'POST', 'PUT', 'DELETE', 'PATCH'}

# 免登录路径：登录页自身、退出、静态资源
_AUTH_EXEMPT = {'/login', '/logout'}


# 未指定持久密钥时，进程重启后需要重新登录。
app.secret_key = _key('SECRET_KEY') or _secrets.token_hex(32)
app.permanent_session_lifetime = _timedelta(days=30)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,          # JS 读不到 cookie，防 XSS 窃取
    SESSION_COOKIE_SAMESITE='Lax',         # 防 CSRF
    SESSION_COOKIE_SECURE=(_key('SESSION_COOKIE_SECURE', '1') != '0'),
)


def _login_enabled() -> bool:
    return bool(WEB_USERNAME and WEB_PASSWORD)


def _check_credentials(username: str, password: str):
    """使用 UTF-8 字节串比较，兼容非 ASCII 的用户名与口令。"""
    for role, expected_user, expected_pass in (
        ('admin', WEB_USERNAME, WEB_PASSWORD),
        ('viewer', VIEWER_USERNAME, VIEWER_PASSWORD),
    ):
        if not expected_user or not expected_pass:
            continue
        user_ok = _hmac.compare_digest((username or '').encode(), expected_user.encode())
        pass_ok = _hmac.compare_digest((password or '').encode(), expected_pass.encode())
        if user_ok and pass_ok:
            return role
    return None


def _current_role():
    """当前请求身份：session 优先，其次 Basic Auth 头。"""
    role = session.get('role')
    if role in ('admin', 'viewer'):
        return role
    auth = request.authorization
    if auth and auth.type == 'basic':
        return _check_credentials(auth.username, auth.password)
    return None


def _current_user():
    if session.get('user'):
        return session['user']
    auth = request.authorization
    return auth.username if auth and auth.type == 'basic' else None


def _local_target(target):
    if not target or not target.startswith('/') or target.startswith('//'):
        return '/'
    if '\\' in target or any(ord(ch) < 32 for ch in target):
        return '/'
    return target


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not _login_enabled():
        return redirect('/')

    # 已登录直接放行，避免重复登录
    if request.method == 'GET' and session.get('role') in ('admin', 'viewer'):
        return redirect(_local_target(request.args.get('next')))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        remember = request.form.get('remember') == 'on'
        role = _check_credentials(username, password)
        if role:
            session.clear()
            session['role'] = role
            session['user'] = username
            session.permanent = remember      # 勾选=30天，否则关浏览器即失效
            return redirect(_local_target(request.form.get('next')))
        return render_template('login.html', error='用户名或密码错误',
                               username=username,
                               next=request.form.get('next', '')), 401

    return render_template('login.html', error=None, username='',
                           next=request.args.get('next', ''))


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    session.clear()
    return redirect('/login')


@app.after_request
def _response_headers(response):
    if request.endpoint != 'static':
        response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@app.before_request
def _require_login():
    if (request.method in _WRITE_METHODS
            and request.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site')):
        return jsonify({'error': '请在当前站点提交请求'}), 403
    if not _login_enabled():
        if (request.remote_addr not in ('127.0.0.1', '::1')
                or request.host.split(':', 1)[0].lower() not in ('localhost', '127.0.0.1')
                or 'X-Forwarded-For' in request.headers or 'Forwarded' in request.headers):
            return jsonify({'error': '演示模式仅供本机访问'}), 403
        if request.method in _WRITE_METHODS:
            return jsonify({'error': '演示模式只读，请先配置管理员账户'}), 403
        return None
    path = request.path
    if path in _AUTH_EXEMPT or path.startswith('/static/'):
        return None

    role = _current_role()
    if role is None:
        # API 请求返回 401 JSON（前端 fetch 能识别）；页面请求跳转登录页
        if path.startswith('/api/'):
            return jsonify({'error': '未登录', 'login_required': True}), 401
        return redirect(url_for('login', next=request.full_path
                                if request.query_string else path))
    if role == 'viewer' and request.method in _WRITE_METHODS:
        return jsonify({'error': '只读账号无权执行此操作'}), 403
    if (request.endpoint in ('auto_trader.manual_trigger', 'auto_trader.confirm_trade')
            and not app.config.get('AI_ENABLED')):
        return jsonify({'error': '尚未启用 AI 模拟交易'}), 403
    return None


@app.route('/api/whoami')
def api_whoami():
    """未配置管理员时仅允许在本机查看演示库。"""
    if not _login_enabled():
        return jsonify({'role': 'viewer', 'user': None, 'login_enabled': False, 'ai_enabled': False, 'notes_enabled': False})
    role = _current_role() or 'viewer'
    identity = dict(role=role, user=_current_user(), login_enabled=True,
                    ai_enabled=bool(app.config.get('AI_ENABLED')),
                    notes_enabled=bool(app.config.get('NOTES_ENABLED')))
    if role == 'admin':
        from features.performance import health_summary
        identity['health'] = health_summary()
    return jsonify(identity), 200, {'Cache-Control': 'private, no-store'}


def save_prices(data: dict):
    db = get_db_conn()
    try:
        for sym, d in data.items():
            if quote_rules.quote_time(d['price'], d.get('quote_ts')) is None:
                continue
            db.execute('''
                INSERT INTO prices
                    (symbol, price, prev_close, company_name, market_cap, pe_ratio,
                     day_high, day_low, volume, updated_at, quote_ts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(symbol) DO UPDATE SET
                    price=excluded.price, prev_close=excluded.prev_close,
                    company_name=COALESCE(NULLIF(excluded.company_name,excluded.symbol),prices.company_name,excluded.symbol),
                    market_cap=COALESCE(excluded.market_cap,prices.market_cap),
                    pe_ratio=COALESCE(excluded.pe_ratio,prices.pe_ratio), day_high=excluded.day_high,
                    day_low=excluded.day_low, volume=excluded.volume,
                    updated_at=excluded.updated_at, quote_ts=excluded.quote_ts
                WHERE prices.quote_ts IS NULL OR prices.quote_ts<=excluded.quote_ts
            ''', (sym, d['price'], d['prev_close'], d['company_name'], d['market_cap'],
                  d['pe_ratio'], d['day_high'], d['day_low'], d['volume'], d['updated_at'],
                  int(d['quote_ts'])))
        db.commit()
    finally:
        db.close()


def _finnhub_fetch(sym: str, *, details=True) -> dict | None:
    """高频刷新只取报价，基本资料由搜索和新增自选时获取。"""
    if not FINNHUB_API_KEY:
        return None
    headers = {'X-Finnhub-Token': FINNHUB_API_KEY}
    try:
        # 当前报价
        quote_rules.limit_finnhub()
        q = _requests.get(f'{FINNHUB_BASE}/quote',
                          params={'symbol': sym}, headers=headers, timeout=10, allow_redirects=False)
        if q.status_code == 429:
            logger.warning(f'  {sym} Finnhub 限流')
            return None
        if q.status_code != 200:
            logger.warning(f'  {sym} Finnhub HTTP {q.status_code}')
            return None
        qd = q.json()
        price = qd.get('c')   # current price
        prev  = qd.get('pc')  # previous close
        high  = qd.get('h')
        low   = qd.get('l')
        tick = quote_rules.quote_time(price, qd.get('t'))
        if tick is None or tick.timestamp() > time.time() + 30:
            logger.warning(f'  {sym} 无有效行情价格或行情时间')
            return None

        # 公司基本信息（市值、名称等）
        name = sym
        market_cap = None
        pe_ratio   = None
        if details:
            name, market_cap, pe_ratio = _company_details(sym, headers)

        return {
            'symbol': sym, 'price': float(price), 'quote_ts': int(tick.timestamp()),
            'prev_close': quote_rules.optional_price(prev), 'company_name': name, 'market_cap': market_cap,
            'pe_ratio': pe_ratio, 'day_high': quote_rules.optional_price(high),
            'day_low': quote_rules.optional_price(low),
            'volume': qd['v'] if type(qd.get('v')) is int and 0 <= qd['v'] < 2**63 else None,
            'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
    except Exception as e:
        logger.warning('行情抓取失败 %s %s', sym, type(e).__name__)
        return None


def _company_details(sym, headers):
    name, market_cap, pe_ratio = sym, None, None
    try:
        quote_rules.limit_finnhub()
        pr = _requests.get(f'{FINNHUB_BASE}/stock/profile2',
                           params={'symbol': sym}, headers=headers, timeout=8, allow_redirects=False)
        if pr.status_code == 200:
            pd_ = pr.json()
            name       = pd_.get('name', sym)
            market_cap = pd_.get('marketCapitalization')  # 单位：百万美元
            if market_cap:
                market_cap = market_cap * 1_000_000
    except Exception:
        pass

    # 市盈率从基本面数据获取
    try:
        quote_rules.limit_finnhub()
        mr = _requests.get(f'{FINNHUB_BASE}/stock/metric',
                           params={'symbol': sym, 'metric': 'all'}, headers=headers, timeout=8, allow_redirects=False)
        if mr.status_code == 200:
            pe_ratio = mr.json().get('metric', {}).get('peAnnual')
    except Exception:
        pass

    return name, market_cap, pe_ratio


_refresh_lock = threading.Lock()
_last_close_attempt = 0.
_last_refresh = {'running': False, 'updated': 0, 'requested': 0}


def fetch_stock_data(symbols, *, details=True, close_day=None):
    """按行情源时间入库。收盘重试不可让盘后报价替代收盘窗口内的价格。"""
    results = {}
    for i, symbol in enumerate(symbols):
        if i:
            time.sleep(1.2)
        quote = _finnhub_fetch(symbol, details=details)
        if quote and (close_day is None or
                      quote_rules.is_close_quote(quote['price'], quote['quote_ts'], close_day)):
            results[symbol] = quote
            save_prices({symbol: quote})
    return results


def _symbols_to_refresh(db, close_only=False):
    holdings = [r[0] for r in db.execute("SELECT symbol FROM holdings WHERE qty>0 ORDER BY symbol")]
    if close_only:
        return holdings
    orders = [r[0] for r in db.execute("SELECT symbol FROM pending_orders WHERE status='pending' ORDER BY id")]
    watch = [r[0] for r in db.execute("SELECT symbol FROM watchlist ORDER BY symbol")]
    return list(dict.fromkeys(orders + holdings + watch))


def refresh_all_prices(*, close_day=None):
    """只在当前任务完成后放行下一次刷新，避免重复扫描挂单。"""
    if not _refresh_lock.acquire(blocking=close_day is not None):
        return False
    try:
        _last_refresh.update(running=True, updated=0, requested=0)
        db = get_db_conn()
        try:
            symbols = _symbols_to_refresh(db, close_only=close_day is not None)
        finally:
            db.close()
        _last_refresh['requested'] = len(symbols)
        data = fetch_stock_data(symbols, details=False, close_day=close_day)
        _last_refresh['updated'] = len(data)
        if close_day is None and is_market_open():
            scan_pending_orders()
        return True
    finally:
        _last_refresh['running'] = False
        _refresh_lock.release()


def _refresh_close_prices():
    global _last_close_attempt
    if _last_close_attempt and time.monotonic() - _last_close_attempt < 55:
        return
    _last_close_attempt = time.monotonic()
    refresh_all_prices(close_day=now_et().date())


def price_update_loop():
    """开市后每五分钟更新一次，休市期间只执行手动或专门的收盘刷新。"""
    last = None
    while True:
        try:
            if is_market_open() and (last is None or time.monotonic() - last >= UPDATE_INTERVAL_SECONDS):
                last = time.monotonic()
                refresh_all_prices()
        except Exception:
            logger.exception('定时行情更新失败')
        time.sleep(15)


# ─── API 路由 ──────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html', login_enabled=_login_enabled())


# 账户
@app.route('/api/account')
def api_account():
    db = get_db()
    if not db.in_transaction:
        db.execute('BEGIN')
    account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
    cash = account['cash'] if account else INITIAL_CASH

    holdings = db.execute('SELECT * FROM holdings WHERE qty > 0').fetchall()
    holding_val = 0.0
    cost_basis  = 0.0
    for h in holdings:
        p = db.execute('SELECT price FROM prices WHERE symbol=?', (h['symbol'],)).fetchone()
        cur = p['price'] if (p and p['price']) else h['avg_cost']
        holding_val += cur * h['qty']
        cost_basis  += h['avg_cost'] * h['qty']

    # 限价买单冻结的现金仍属于账户资产，只是暂时不可动用。
    # 必须计入总资产，否则挂单期间侧边栏会比收益曲线少一截，看起来像凭空亏损。
    # 这里与 equity_curve.take_snapshot() 保持完全一致的口径。
    frozen = db.execute(
        "SELECT COALESCE(SUM(frozen_cash), 0) AS total FROM pending_orders "
        "WHERE status='pending'"
    ).fetchone()
    frozen_cash = (frozen['total'] if frozen else 0.0) or 0.0

    # 累计外部注资：充值不是收益，必须从盈亏基数里剔除
    dep_row = db.execute(
        "SELECT COALESCE(SUM(total), 0) AS d FROM transactions WHERE type='deposit'"
    ).fetchone()
    net_deposits = (dep_row['d'] if dep_row else 0.0) or 0.0

    total     = cash + holding_val + frozen_cash
    pnl       = holding_val - cost_basis
    pnl_pct   = (pnl / cost_basis * 100) if cost_basis > 0 else 0.0
    total_chg, return_pct = live_position_metrics(db, holding_val)

    return jsonify({
        'cash':         round(cash, 2),
        'generation':   account_ops.generation(db),
        'frozen_cash':  round(frozen_cash, 2),
        'holding_val':  round(holding_val, 2),
        'cost_basis':   round(cost_basis, 2),
        'total':        round(total, 2),
        'pnl':          round(pnl, 2),
        'pnl_pct':      round(pnl_pct, 2),
        'total_chg':    round(total_chg, 2),
        'return_pct':   return_pct,
        'net_deposits': round(net_deposits, 2),
        'initial':      INITIAL_CASH,
    })


# 自选股 & 价格
@app.route('/api/watchlist', methods=['GET'])
def api_watchlist_get():
    db = get_db()
    rows = db.execute('''
        SELECT w.symbol, p.price, p.prev_close, p.company_name,
               p.day_high, p.day_low, p.volume, p.updated_at, p.quote_ts
        FROM watchlist w
        LEFT JOIN prices p ON w.symbol = p.symbol
        ORDER BY w.added_at
    ''').fetchall()
    result = []
    for r in rows:
        price = r['price']
        prev  = r['prev_close']
        chg   = round(price - prev, 4) if (price and prev) else None
        chg_pct = round(chg / prev * 100, 2) if (chg is not None and prev) else None
        result.append({
            'symbol':       r['symbol'],
            'price':        round(price, 2) if price else None,
            'prev_close':   round(prev, 2)  if prev  else None,
            'change':       chg,
            'change_pct':   chg_pct,
            'company_name': r['company_name'],
            'day_high':     round(r['day_high'], 2) if r['day_high'] else None,
            'day_low':      round(r['day_low'],  2) if r['day_low']  else None,
            'volume':       r['volume'],
            'updated_at':   r['updated_at'],
            'quote_ts':     r['quote_ts'],
            'quote_fresh':  quote_rules.is_fresh_quote(price, r['quote_ts']),
        })
    return jsonify(result)


@app.route('/api/watchlist', methods=['POST'])
def api_watchlist_add():
    sym = request.json.get('symbol', '')
    if not isinstance(sym, str) or not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', sym.upper().strip()):
        return jsonify({'error': '请提供有效股票代码'}), 400
    sym = sym.upper().strip()
    db = get_db()
    db.execute('INSERT OR IGNORE INTO watchlist (symbol) VALUES (?)', (sym,))
    db.commit()
    # 立即抓取该股票价格
    if FINNHUB_API_KEY:
        threading.Thread(target=fetch_stock_data, args=([sym],), daemon=True).start()
    return jsonify({'ok': True, 'symbol': sym})


@app.route('/api/watchlist/<symbol>', methods=['DELETE'])
def api_watchlist_del(symbol):
    db = get_db()
    db.execute('DELETE FROM watchlist WHERE symbol=?', (symbol.upper(),))
    db.commit()
    return jsonify({'ok': True})


# 搜索
@app.route('/api/search')
def api_search():
    q = request.args.get('q', '').upper().strip()
    if not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', q):
        return jsonify({'error': '请提供有效股票代码'}), 400
    d = _finnhub_fetch(q)
    if not d:
        return jsonify({'error': '没有可用报价，请检查行情配置及股票代码'}), 404
    if _current_role() == 'admin':
        save_prices({q: d})
    price = d['price']
    prev  = d['prev_close']
    chg   = round(price - prev, 4) if (price and prev) else None
    chg_pct = round(chg / prev * 100, 2) if (chg is not None and prev) else None
    return jsonify({**d, 'change': chg, 'change_pct': chg_pct})


# 持仓
@app.route('/api/holdings')
def api_holdings():
    db = get_db()
    rows = db.execute('SELECT * FROM holdings WHERE qty > 0').fetchall()
    result = []
    total_val = 0.0
    for h in rows:
        p = db.execute('SELECT price, company_name, quote_ts FROM prices WHERE symbol=?', (h['symbol'],)).fetchone()
        cur  = p['price'] if (p and p['price']) else h['avg_cost']
        val  = cur * h['qty']
        pnl  = (cur - h['avg_cost']) * h['qty']
        pnl_pct = (cur - h['avg_cost']) / h['avg_cost'] * 100 if h['avg_cost'] else 0
        total_val += val
        result.append({
            'symbol':       h['symbol'],
            'qty':          h['qty'],
            'avg_cost':     round(h['avg_cost'], 2),
            'current_price': round(cur, 2),
            'quote_ts':      p['quote_ts'] if p else None,
            'quote_fresh':   bool(p and quote_rules.is_fresh_quote(p['price'], p['quote_ts'])),
            'cost_fallback': not (p and p['price']),
            'value':        round(val, 2),
            'pnl':          round(pnl, 2),
            'pnl_pct':      round(pnl_pct, 2),
            'company_name': p['company_name'] if p else h['symbol'],
        })
    result.sort(key=lambda x: x['value'], reverse=True)
    for r in result:
        r['weight'] = round(r['value'] / total_val * 100, 1) if total_val > 0 else 0
    return jsonify(result)


# 交易
@app.route('/api/trade', methods=['POST'])
def api_trade():
    return account_ops.execute_command(_market_order)


def _market_order(db, data):
    action = data.get('action')
    symbol = str(data.get('symbol') or '').upper().strip()
    qty = data.get('qty')

    if action not in ('buy', 'sell'):
        return jsonify({'error': '无效操作'}), 400
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,19}', symbol):
        return jsonify(error='股票代码格式错误'), 400
    if isinstance(qty, str) and qty.isascii() and qty.isdecimal() and len(qty) <= 16:
        qty = int(qty)
    if type(qty) is not int or not 0 < qty <= 2**53 - 1:
        return jsonify(error='股数必须为正整数'), 400
    now = now_et()
    if not is_market_open(now):
        return jsonify(error='当前休市，市价单仅在美股常规交易时段成交，可改挂限价单'), 409

    # 获取当前价格
    p = db.execute('SELECT price,quote_ts FROM prices WHERE symbol=?', (symbol,)).fetchone()
    if not p or not quote_rules.is_fresh_quote(p['price'], p['quote_ts'], now):
        return jsonify(error='行情缺失、过期或不在当前交易时段，请刷新核对后重新提交'), 409
    if not can_trade(db):
        return jsonify(error='本周交易配额已用完'), 409
    price = p['price']
    total = price * qty
    if not math.isfinite(total) or math.ulp(total) > .01:
        return jsonify(error='订单金额超出可精确记账的范围'), 400

    # 计算监管费用（卖出时产生 SEC Section 31 + FINRA TAF）
    fees    = calc_fees(action, qty, price)
    fee_amt = fees['total_fee']

    account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
    cash = account['cash']

    if action == 'buy':
        if total + fee_amt > cash:
            return jsonify({'error': f'资金不足，需要 ${total:,.2f}，可用 ${cash:,.2f}'}), 400
        db.execute('UPDATE account SET cash=? WHERE id=1', (cash - total - fee_amt,))
        h = db.execute('SELECT qty, avg_cost FROM holdings WHERE symbol=?', (symbol,)).fetchone()
        if h:
            new_qty  = h['qty'] + qty
            new_cost = (h['avg_cost'] * h['qty'] + price * qty) / new_qty
            db.execute('UPDATE holdings SET qty=?, avg_cost=? WHERE symbol=?', (new_qty, new_cost, symbol))
        else:
            db.execute('INSERT INTO holdings (symbol, qty, avg_cost) VALUES (?,?,?)', (symbol, qty, price))
        note = f'买入 {qty} 股 @ ${price:.2f}｜无监管费'

    else:  # sell
        h = db.execute('SELECT qty, avg_cost FROM holdings WHERE symbol=?', (symbol,)).fetchone()
        if not h or h['qty'] < qty:
            return jsonify({'error': f'持仓不足，当前持有 {h["qty"] if h else 0} 股'}), 400
        new_qty  = h['qty'] - qty
        proceeds = total - fee_amt   # 卖出实际到账 = 总额 - 监管费
        db.execute('UPDATE account SET cash=? WHERE id=1', (cash + proceeds,))
        if new_qty == 0:
            db.execute('DELETE FROM holdings WHERE symbol=?', (symbol,))
        else:
            db.execute('UPDATE holdings SET qty=? WHERE symbol=?', (new_qty, symbol))
        note = f'卖出 {qty} 股 @ ${price:.2f}｜{fees["breakdown"]}'

    # source='manual' 标明这是人工下单，与 AI 的 watchlist / radar_pick 区分开，
    # 归因分析时才能把"人做的决策"和"模型做的决策"分开统计
    db.execute('''
        INSERT INTO transactions (type, symbol, qty, price, total, fee, note, source)
        VALUES (?,?,?,?,?,?,?,'manual')
    ''', (action, symbol, qty, price, total, fee_amt, note))
    record_trade(source='manual', action=action, symbol=symbol, db=db)
    return {
        'ok':       True,
        'price':    price,
        'total':    round(total, 2),
        'fee':      round(fee_amt, 4),
        'proceeds': round(total - fee_amt, 2),
    }


# 交易记录
@app.route('/api/transactions')
def api_transactions():
    limit = int(request.args.get('limit', 50))
    db = get_db()
    include_links = request.args.get('ai_links') == '1'
    own_view = include_links and not db.in_transaction
    if own_view:
        db.execute('BEGIN')
    try:
        rows = [dict(r) for r in db.execute(
            'SELECT * FROM transactions ORDER BY id DESC LIMIT ?', (limit,)
        )]
        if include_links and rows:
            from features.ai_attribution import match_ai_trades
            # 全账本核对以排除当前页之外的重复候选，且和本页流水使用同一读视图。
            links, log_ids = {}, {}
            try:
                match_ai_trades(db, log_links=links)
                if links:
                    # 核对函数以 rowid 标记批次，详情接口按 id 读取。
                    log_ids = {batch: key for batch, key in db.execute(
                        'SELECT rowid, id FROM ai_trade_logs'
                    ) if type(key) is int and key > 0}
            except Exception as exc:
                logger.warning('交易记录暂时无法关联 AI 决策 %s', type(exc).__name__)
            for row in rows:
                row['ai_log_id'] = log_ids.get(links.get(row['id']))
    finally:
        if own_view:
            db.rollback()
    return jsonify(rows)


# 充值
@app.route('/api/deposit', methods=['POST'])
def api_deposit():
    return account_ops.execute_command(account_ops.deposit)


# 重置账户
@app.route('/api/reset', methods=['POST'])
def api_reset():
    return account_ops.execute_command(account_ops.reset)


# 手动刷新价格
@app.route('/api/refresh', methods=['POST'])
def api_refresh():
    if not _refresh_lock.locked():
        threading.Thread(target=refresh_all_prices, daemon=True).start()
    return jsonify({'ok': True, 'message': '正在更新行情'})


# 价格更新时间
@app.route('/api/update_time')
def api_update_time():
    db = get_db()
    row = db.execute('SELECT MAX(updated_at) as t FROM prices').fetchone()
    return jsonify(updated_at=row['t'] if row else None, **_last_refresh)


# ─── 启动 ──────────────────────────────────────────────────────────────────────

def initialize_storage(*, background=False):
    """初始化表结构。只有显式启动服务且已配置账户时才运行后台任务。"""
    background = bool(background and _login_enabled())
    quotes = bool(background and FINNHUB_API_KEY)
    init_db()
    init_trade_frequency()
    init_limit_orders(background=background)
    db = get_db_conn()
    try:
        account_ops.init_exit_rule(db)
        db.commit()
    finally:
        db.close()
    if quotes:
        quote_rules.register_close_refresh(_refresh_close_prices)
    init_equity_curve(FINNHUB_API_KEY, background=quotes)
    init_auto_trader_db()
    init_human_insights_table()
    init_weekly_report(background=background)
    from features.market_quality import start_reconciliation
    start_reconciliation(TD_API_KEY, AV_API_KEY, background=bool(background and (TD_API_KEY or AV_API_KEY)))
    if quotes:
        threading.Thread(target=price_update_loop, daemon=True).start()
    if background and app.config['AI_ENABLED']:
        start_auto_trader_scheduler(FINNHUB_API_KEY, DEEPSEEK_API_KEY, AV_API_KEY, TD_API_KEY)


if __name__ == '__main__':
    initialize_storage(background=True)
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False)
