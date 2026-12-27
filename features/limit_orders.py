"""模拟挂单。买单先冻结资金，所有结算在同一 SQLite 写事务内完成。

DAY 有效期按美东常规交易时段处理。收盘后或休市日下单顺延至下一交易日。
下单可使用 Idempotency-Key 或 client_order_id 区分重试与有意重复的订单。
"""

import logging
import math
import re
import threading
import time
from datetime import date, datetime, timedelta

from flask import Blueprint, jsonify, request

from database import get_db, get_db_conn
from features.account_ops import generation as account_generation
from features.market_hours import (
    CALENDAR_THROUGH, TZ_ET, is_market_open, now_et, is_trading_day, market_close_time,
)
from features.quote_rules import is_fresh_quote
from features.trade_fees import calc_fees
from features.trade_frequency import can_trade, record_trade, is_exempt_enabled

logger = logging.getLogger(__name__)
limit_orders_bp = Blueprint('limit_orders', __name__)
ORDER_NAMES = {
    'limit_buy': '限价买入', 'limit_sell': '限价卖出',
    'stop_loss': '止损卖出', 'take_profit': '止盈卖出',
}
PROTECTIVE = ('stop_loss', 'take_profit')
MAX_QTY = 2**53 - 1  # 与市价单一致，前端能精确表示的最大整数


def init_limit_orders(*, background=True):
    """
    由 app.py 在启动时调用，初始化数据库表并启动到期检查线程
    """
    _init_db()
    if not background:
        return
    _expire_day_orders()  # 进程可能错过了收盘，启动时先释放已过期的冻结资金
    t = threading.Thread(target=_expiry_watcher_loop, daemon=True, name="LimitOrderExpiryWatcher")
    t.start()
    logger.info('[limit_orders] 订单到期监听线程已启动')


def _init_db():
    """初始化 pending_orders 表"""
    db = get_db_conn()
    try:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS pending_orders (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol       TEXT    NOT NULL,
                order_type   TEXT    NOT NULL,  -- limit_buy|limit_sell|stop_loss|take_profit
                qty          INTEGER NOT NULL,
                target_price REAL    NOT NULL,
                status       TEXT    NOT NULL DEFAULT 'pending',
                                               -- pending|filled|cancelled|expired
                expire_type  TEXT    NOT NULL DEFAULT 'gtc',  -- day|gtc
                frozen_cash  REAL    NOT NULL DEFAULT 0.0,    -- 仅 limit_buy 有值
                note         TEXT,
                created_at   TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
                filled_at    TEXT,
                filled_price REAL
            );

            CREATE INDEX IF NOT EXISTS idx_orders_status
                ON pending_orders(status);
            CREATE INDEX IF NOT EXISTS idx_orders_symbol
                ON pending_orders(symbol);
        ''')
        with db:
            db.execute('BEGIN IMMEDIATE')
            columns = {r['name'] for r in db.execute('PRAGMA table_info(pending_orders)')}
            if 'expires_on' not in columns:
                db.execute('ALTER TABLE pending_orders ADD COLUMN expires_on TEXT')
            if 'client_order_id' not in columns:
                db.execute('ALTER TABLE pending_orders ADD COLUMN client_order_id TEXT')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_client_order_id
                          ON pending_orders(client_order_id) WHERE client_order_id IS NOT NULL''')
    finally:
        db.close()
    logger.info('[limit_orders] 数据库表初始化完成')


def _day_session(at):
    """美东当日盘前或盘中下的单当日有效，其余顺延至下一个开市日。"""
    day = at.date()
    if is_trading_day(day) and at.time() < market_close_time(day):
        return day
    while day.year <= CALENDAR_THROUGH:
        day += timedelta(days=1)
        if is_trading_day(day):
            return day
    return None


def _expired(order, at):
    if order['expire_type'] != 'day':
        return False
    if order['expires_on']:
        day = date.fromisoformat(order['expires_on'])
    else:
        # 旧版 created_at 是 SQLite datetime('now','localtime')，按服务器本地时间转换。
        placed = datetime.fromisoformat(order['created_at']).astimezone(TZ_ET)
        day = _day_session(placed)
    if day is None or at.date() < day:
        return False
    return at.date() > day or not is_trading_day(day) or at.time() >= market_close_time(day)


def _finish_pending(db, order, status):
    """调用方持有写事务。先按状态认领订单，只有认领成功才退还冻结资金。"""
    changed = db.execute(
        "UPDATE pending_orders SET status=? WHERE id=? AND status='pending'",
        (status, order['id'])
    ).rowcount
    if not changed:
        return False
    if order['order_type'] == 'limit_buy':
        frozen = order['frozen_cash']
        if not math.isfinite(frozen) or frozen < 0:
            raise ValueError('冻结金额无效')
        account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
        if not account or not math.isfinite(account['cash'] + frozen):
            raise ValueError('无法退还冻结金额')
        db.execute('UPDATE account SET cash=cash+? WHERE id=1', (frozen,))
    return True


def _expire_due(db, at):
    orders = db.execute("""
        SELECT * FROM pending_orders WHERE status='pending' AND expire_type='day'
    """).fetchall()
    for order in orders:
        if _expired(order, at):
            _finish_pending(db, order, 'expired')


def _parse_qty(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,16}', value):
        value = int(value)
    if type(value) is int and 0 < value <= MAX_QTY:
        return value
    return None


def _place_order(db, symbol, order_type, qty, target_price, expire_type,
                 client_order_id=None, generation=None):
    if not isinstance(symbol, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,19}', symbol.strip()):
        return {'error': '请提供有效股票代码'}
    symbol = symbol.strip().upper()
    if not isinstance(order_type, str) or order_type not in ORDER_NAMES:
        return {'error': '不支持的订单类型'}
    qty = _parse_qty(qty)
    if qty is None:
        return {'error': '数量必须为正整股'}
    try:
        target_price = 0 if isinstance(target_price, bool) else float(target_price)
    except (TypeError, ValueError, OverflowError):
        return {'error': '目标价格无效'}
    total = target_price * qty
    if target_price <= 0 or not math.isfinite(total):
        return {'error': '目标价格和交易金额必须为有限正数'}
    if math.ulp(total) > .01:
        return {'error': '订单金额超出可精确记账的范围'}
    if expire_type not in ('day', 'gtc'):
        return {'error': '有效期类型必须为 day 或 gtc'}
    if client_order_id is not None and (not isinstance(client_order_id, str)
            or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', client_order_id)):
        return {'error': '无效的下单请求编号'}

    with db:
        db.execute('BEGIN IMMEDIATE')
        if generation is not None and generation != str(account_generation(db)):
            return {'error': '账户已重置，请刷新页面后重试', 'conflict': True}
        at = now_et()
        _expire_due(db, at)
        if client_order_id:
            prior = db.execute(
                'SELECT * FROM pending_orders WHERE client_order_id=?', (client_order_id,)
            ).fetchone()
            if prior:
                fields = ('symbol', 'order_type', 'qty', 'target_price', 'expire_type')
                if tuple(prior[k] for k in fields) != (symbol, order_type, qty, target_price, expire_type):
                    return {'error': '该请求编号已用于不同挂单', 'conflict': True}
                frozen = prior['frozen_cash'] if prior['status'] == 'pending' else 0.
                return {'ok': True, 'order_id': prior['id'], 'replayed': True,
                        'status': prior['status'], 'frozen_cash': round(frozen, 2)}

        expires_on = None
        if expire_type == 'day':
            session = _day_session(at)
            if session is None:
                return {'error': '缺少下一交易日的交易日历，暂不能提交当日有效订单'}
            expires_on = session.isoformat()
        frozen = 0.0
        if order_type == 'limit_buy':
            frozen = total + calc_fees('buy', qty, target_price)['total_fee']
            account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
            if not account or not math.isfinite(account['cash']) or not math.isfinite(frozen):
                return {'error': '账户余额或冻结金额无效'}
            if account['cash'] < frozen:
                return {'error': f'资金不足，需冻结 {frozen:,.2f} 美元，可用 {account["cash"]:,.2f} 美元'}
            if account['cash'] - frozen >= account['cash']:
                return {'error': '订单金额过小，无法准确冻结资金'}
            db.execute('UPDATE account SET cash=cash-? WHERE id=1', (frozen,))
        else:
            holding = db.execute('SELECT qty FROM holdings WHERE symbol=?', (symbol,)).fetchone()
            available = holding['qty'] if holding else 0
            if order_type in PROTECTIVE:
                prior = db.execute("""
                    SELECT 1 FROM pending_orders
                    WHERE symbol=? AND order_type=? AND status='pending'
                """, (symbol, order_type)).fetchone()
                if prior:
                    return {'error': f'{symbol} 已存在{ORDER_NAMES[order_type]}单，请先撤销后再设置'}
            else:
                # 普通卖单不能多次预占同一份持仓。保护单允许止损和止盈同时存在。
                available -= db.execute("""
                    SELECT COALESCE(SUM(qty),0) FROM pending_orders
                    WHERE symbol=? AND order_type='limit_sell' AND status='pending'
                """, (symbol,)).fetchone()[0]
            if qty > available:
                return {'error': f'持仓不足，当前可挂 {max(0, available)} 股'}

        note = f'{ORDER_NAMES[order_type]} {qty}股 @ ${target_price:.2f} [{expire_type.upper()}]'
        cursor = db.execute("""
            INSERT INTO pending_orders
                (symbol, order_type, qty, target_price, expire_type, frozen_cash, note,
                 expires_on, client_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (symbol, order_type, qty, target_price, expire_type, frozen, note,
              expires_on, client_order_id))
        return {'ok': True, 'order_id': cursor.lastrowid, 'frozen_cash': round(frozen, 2)}


def _cancel_order(db, order_id):
    if not 0 < order_id < 2**63:
        return {'error': '无效的订单编号'}
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute("SELECT * FROM pending_orders WHERE id=? AND status='pending'",
                           (order_id,)).fetchone()
        if not order:
            return {'error': '订单不存在或已不在挂单状态'}
        if _expired(order, now_et()):
            _finish_pending(db, order, 'expired')
            return {'error': '订单已过期'}
        _finish_pending(db, order, 'cancelled')
        return {'ok': True}


def _fill_order(db, order, filled_price=None):
    """按锁内最新状态撮合。旧扫描结果只能提供订单 ID，不能用作成交价。"""
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute("""
            SELECT o.*, p.price, p.quote_ts
            FROM pending_orders o LEFT JOIN prices p ON p.symbol=o.symbol
            WHERE o.id=? AND o.status='pending'
        """, (order['id'],)).fetchone()
        if not order:
            return False
        at = now_et()
        if _expired(order, at):
            _finish_pending(db, order, 'expired')
            return False
        if not is_market_open(at) or not is_fresh_quote(order['price'], order['quote_ts'], at):
            return False

        symbol, kind = order['symbol'], order['order_type']
        qty, target, price = _parse_qty(order['qty']), order['target_price'], order['price']
        if kind not in ORDER_NAMES or not qty or not math.isfinite(target) or target <= 0:
            return False
        if kind in ('limit_buy', 'stop_loss'):
            if price > target:
                return False
        elif price < target:
            return False

        action = 'buy' if kind == 'limit_buy' else 'sell'
        total = price * qty
        if total <= 0 or not math.isfinite(total) or math.ulp(total) > .01:
            return False
        fees = calc_fees(action, qty, price)
        fee = fees['total_fee']
        if not math.isfinite(fee) or fee < 0:
            return False
        holding = db.execute('SELECT qty, avg_cost FROM holdings WHERE symbol=?', (symbol,)).fetchone()
        held = holding['qty'] if holding else 0
        account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
        if not account:
            raise ValueError('账户不存在')
        if action == 'buy':
            frozen = order['frozen_cash']
            if not math.isfinite(frozen) or frozen < 0 or held + qty > MAX_QTY:
                return False
            # 冻结金额先抵扣本次成本，差额含手续费。旧订单可能没有预留手续费。
            cash = account['cash'] + (frozen - (total + fee))
            old_cost = holding['avg_cost'] * held if holding else 0
            new_avg = (old_cost + total) / (held + qty)
            if not math.isfinite(new_avg):
                return False
        else:
            if held < qty:
                return False
            cash = account['cash'] + (total - fee)
        if not math.isfinite(cash) or cash < 0 or math.ulp(cash) > .01:
            return False

        exempt = kind in PROTECTIVE and is_exempt_enabled(db)
        if not exempt and not can_trade(db):
            return False
        claimed = db.execute("""
            UPDATE pending_orders
            SET status='filled', filled_at=datetime('now','localtime'), filled_price=?
            WHERE id=? AND status='pending'
        """, (price, order['id'])).rowcount
        if not claimed:
            return False

        db.execute('UPDATE account SET cash=? WHERE id=1', (cash,))
        if action == 'buy':
            if holding:
                db.execute('UPDATE holdings SET qty=?, avg_cost=? WHERE symbol=?',
                           (held + qty, new_avg, symbol))
            else:
                db.execute('INSERT INTO holdings (symbol, qty, avg_cost) VALUES (?,?,?)',
                           (symbol, qty, new_avg))
        elif qty == held:
            db.execute('DELETE FROM holdings WHERE symbol=?', (symbol,))
        else:
            db.execute('UPDATE holdings SET qty=? WHERE symbol=?', (held - qty, symbol))
        db.execute("""
            INSERT INTO transactions
                (type, symbol, qty, price, total, fee, note, source, signal_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'limit_order', ?)
        """, (action, symbol, qty, price, total, fee,
              f'{ORDER_NAMES[kind]}成交 @ ${price:.2f}｜{fees["breakdown"]}', kind))
        # 与订单、现金、持仓和成交记录同一事务，配额写入失败必须整单回滚。
        record_trade(source='limit_order', action=action, symbol=symbol, exempt=exempt,
                     note=f'{kind} @ ${price:.2f}', db=db)
    logger.info('[limit_orders] 订单 #%s 成交 %s %s %s 股 @ %.2f',
                order['id'], symbol, kind, qty, price)
    return True


def scan_pending_orders():
    """每单使用独立事务。扫描与其他线程交错时，成交前复核订单与报价。"""
    db = get_db_conn()
    try:
        orders = db.execute("""
            SELECT id FROM pending_orders WHERE status='pending' ORDER BY id
        """).fetchall()
        for order in orders:
            try:
                _fill_order(db, order)
            except Exception:
                logger.exception('[limit_orders] 订单 #%s 撮合失败，已回滚', order['id'])
    finally:
        db.close()


def _expiry_watcher_loop():
    while True:
        time.sleep(30)
        try:
            _expire_day_orders()
        except Exception:
            logger.exception('[limit_orders] 到期处理出错')


def _expire_day_orders():
    """启动、跨日、休市与提前收盘时均可重复运行。"""
    db = get_db_conn()
    try:
        if db.execute("SELECT 1 FROM pending_orders WHERE status='pending' AND expire_type='day' LIMIT 1").fetchone():
            with db:
                db.execute('BEGIN IMMEDIATE')
                _expire_due(db, now_et())
    finally:
        db.close()


@limit_orders_bp.route('/api/orders', methods=['POST'])
def api_place_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求内容必须是 JSON 对象'}), 400
    key = request.headers.get('Idempotency-Key', data.get('client_order_id'))
    result = _place_order(
        get_db(), data.get('symbol'), data.get('order_type'), data.get('qty'),
        data.get('target_price'), data.get('expire_type', 'gtc'), client_order_id=key,
        generation=request.headers.get('X-Account-Generation')
    )
    if result.get('conflict'):
        return jsonify(result), 409
    return jsonify(result), 400 if 'error' in result else 200


@limit_orders_bp.route('/api/orders', methods=['GET'])
def api_get_orders():
    """
    GET /api/orders?status=pending
    查看挂单列表，status 可选: pending | filled | cancelled | expired | all
    默认只返回 pending
    """
    status = request.args.get('status', 'pending')
    db = get_db()

    if status == 'all':
        rows = db.execute(
            'SELECT * FROM pending_orders ORDER BY created_at DESC'
        ).fetchall()
    else:
        rows = db.execute(
            'SELECT * FROM pending_orders WHERE status=? ORDER BY created_at DESC',
            (status,)
        ).fetchall()

    orders = []
    for r in rows:
        o = dict(r)
        o.pop('client_order_id', None)
        # 附加当前价格和距目标价的差距百分比
        p = db.execute('SELECT price FROM prices WHERE symbol=?', (r['symbol'],)).fetchone()
        current_price = p['price'] if p else None
        o['current_price'] = round(current_price, 2) if current_price else None
        if current_price and r['target_price']:
            o['gap_pct'] = round((r['target_price'] / current_price - 1) * 100, 2)
        else:
            o['gap_pct'] = None

        o['order_type_cn'] = ORDER_NAMES.get(r['order_type'], r['order_type'])
        orders.append(o)

    return jsonify(orders)


@limit_orders_bp.route('/api/orders/<int:order_id>', methods=['DELETE'])
def api_cancel_order(order_id: int):
    """
    DELETE /api/orders/<id>
    撤销挂单，limit_buy 自动退还冻结现金
    """
    db = get_db()
    result = _cancel_order(db, order_id)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@limit_orders_bp.route('/api/orders/history')
def api_order_history():
    """
    GET /api/orders/history
    查看已成交、已过期、已撤销的历史订单
    """
    db = get_db()
    rows = db.execute('''
        SELECT * FROM pending_orders
        WHERE status IN ('filled', 'cancelled', 'expired')
        ORDER BY created_at DESC
        LIMIT 100
    ''').fetchall()
    return jsonify([{k: r[k] for k in r.keys() if k != 'client_order_id'} for r in rows])
