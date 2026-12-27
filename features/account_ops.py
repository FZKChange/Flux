"""模拟账户命令的事务边界、重复提交防护和重置归档。"""
import json
import math
import zlib

from flask import jsonify, request

from database import INITIAL_CASH, get_db


def init_account_ops(db):
    db.execute("""CREATE TABLE IF NOT EXISTS account_archives (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        archived_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        payload BLOB NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS account_requests (
        request_key TEXT PRIMARY KEY, generation INTEGER NOT NULL,
        route TEXT NOT NULL, body TEXT NOT NULL, response TEXT NOT NULL
    )""")


def generation(db):
    return db.execute('SELECT coalesce(max(id),0) FROM account_archives').fetchone()[0]


def init_exit_rule(db):
    """在挂单表已初始化后安装。手动、AI、挂单清仓使用同一取消规则。"""
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS cancel_sells_on_exit AFTER DELETE ON holdings
        BEGIN
            UPDATE pending_orders SET status='cancelled', note='持仓已清空'
            WHERE symbol=OLD.symbol AND status='pending'
              AND order_type IN ('limit_sell','stop_loss','take_profit');
        END
    """)


def execute_command(handler):
    """同一请求重试只返回原回执。不同输入不能复用该回执。"""
    data = request.get_json(silent=True) or {}
    key = request.headers.get('Idempotency-Key', '').strip()
    if not isinstance(data, dict) or len(key) > 128:
        return jsonify(error='请求格式有误'), 400
    try:
        body = json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':'))
    except (TypeError, ValueError):
        return jsonify(error='请输入有效的数值'), 400
    if len(body) > 2048:
        return jsonify(error='请求内容过长'), 400
    db = get_db()
    with db:
        db.execute('BEGIN IMMEDIATE')
        current = generation(db)
        client = request.headers.get('X-Account-Generation')
        if key:
            receipt = db.execute('SELECT * FROM account_requests WHERE request_key=?', (key,)).fetchone()
            if receipt:
                if (receipt['route'] == request.path and receipt['body'] == body
                        and receipt['generation'] == current):
                    return jsonify(json.loads(receipt['response']))
                return jsonify(error='该请求已经处理，请刷新后重新操作'), 409
        if client is not None and client != str(current):
            return jsonify(error='账户已重置，请刷新后再操作'), 409
        result = handler(db, data)
        if isinstance(result, tuple):
            db.rollback()
            return result
        if key:
            db.execute('INSERT INTO account_requests VALUES(?,?,?,?,?)',
                       (key, generation(db), request.path, body, json.dumps(result, allow_nan=False)))
        return jsonify(result)


def deposit(db, data):
    raw = data.get('amount')
    try:
        amount = float(raw)
    except (ValueError, TypeError, OverflowError):
        amount = 0.
    cash = db.execute('SELECT cash FROM account WHERE id=1').fetchone()[0]
    if (isinstance(raw, bool) or not math.isfinite(amount) or amount <= 0 or
            not math.isfinite(cash + amount) or math.ulp(cash + amount) > .01 or
            cash + amount <= cash):
        return jsonify(error='充值金额无效或超出可精确记账的范围'), 400
    db.execute('UPDATE account SET cash=cash+? WHERE id=1', (amount,))
    db.execute("""INSERT INTO transactions(type,symbol,qty,price,total,fee,note)
                  VALUES('deposit','CASH',1,?,?,0.0,'虚拟充值')""", (amount, amount))
    return {'ok': True}


def reset(db, data):
    # 只有用户在已打开的账户中明确确认重置时才创建新批次。启动和升级均不调用。
    if data.get('confirm') is not True or request.headers.get('X-Account-Generation') is None:
        return jsonify(error='请刷新页面并确认重置当前模拟账户'), 409
    tables = ('holdings', 'transactions', 'pending_orders', 'equity_snapshots',
              'weekly_reports', 'ai_trade_logs')
    previous = {name: [dict(r) for r in db.execute('SELECT * FROM ' + name)]
                for name in ('account', *tables)}
    payload = zlib.compress(json.dumps(previous, ensure_ascii=False, allow_nan=False).encode('utf-8'))
    db.execute('INSERT INTO account_archives(payload) VALUES(?)', (payload,))
    for table in tables:
        db.execute('DELETE FROM ' + table)
    # 保留 sqlite_sequence、当周配额和 AI 调度窗口，避免旧 ID 重用及重复执行。
    db.execute('UPDATE account SET cash=? WHERE id=1', (INITIAL_CASH,))
    return {'ok': True, 'generation': generation(db)}
