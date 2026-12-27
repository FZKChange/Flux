# -*- coding: utf-8 -*-
"""
features/trade_frequency.py
交易频次控制模块

功能:
  1. 每周交易次数硬上限(买卖合计,手动交易同样计入)
  2. 限价单触发的止损/止盈可豁免配额(默认开启,可在设置中关闭)
  3. 提供配额状态查询,供前端徽章显示和 AI prompt 注入使用

交易周定义:
  以北京时间周六 06:00 为一周起点。
  周标识(week_key)为该周起点的日期字符串。
  换周后旧记录自然不再被统计,无需定时重置任务。

【v2 变更】懒初始化守卫
  所有对外接口在访问数据库前会自动确保表已存在(_ensure_tables()),
  不再依赖 app.py 启动时显式调用 init_tables()。
  init_tables() 仍保留并推荐在 app.py 中调用(启动即建表,更直观),
  但即使漏调,后台线程也能正常工作。

集成点:
  - app.py:            注册 blueprint,启动时调用 init_tables()(推荐但非必需)
  - auto_trader.py:    交易前调用 can_trade(),成交后调用 record_trade();
                        prompt 中注入 quota_prompt_text()
  - 手动交易路由:       成交后调用 record_trade(source='manual')
  - features/limit_orders.py: 止损/止盈成交后调用
                        record_trade(source='limit_order', exempt=is_exempt_enabled())
"""

import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request

from database import get_db, get_db_conn

logger = logging.getLogger(__name__)

trade_frequency_bp = Blueprint('trade_frequency', __name__)

ET_TZ = ZoneInfo('America/New_York')
UTC_TZ = ZoneInfo('UTC')
BJ_TZ = ZoneInfo('Asia/Shanghai')

# ---------- 默认设置 ----------
DEFAULT_WEEKLY_LIMIT = 5          # 公开演示默认每周额度
DEFAULT_EXEMPT_STOP_ORDERS = 1    # 限价单触发的止损/止盈是否豁免配额(1=豁免)

QUOTA_MIN = 0                     # 0 = 本周完全停手
QUOTA_MAX = 10                    # 上限防手滑,过大会破坏低频交易前提

# 用户在前端编辑的值 —— 下一周生效
SETTING_WEEKLY_LIMIT = 'weekly_trade_limit'
# 本周实际生效的额度快照,以及它所属的周
SETTING_ACTIVE_LIMIT = 'active_weekly_limit'
SETTING_ACTIVE_WEEK  = 'active_week_key'
SETTING_EXEMPT_STOP = 'exempt_stop_orders'

# 本周手动补充的额度（管理员操作，跨周自动清零）
SETTING_ACTIVE_BONUS  = 'active_week_bonus'
SETTING_ACTIVE_TOPUPS = 'active_week_topups'     # 本周补充操作次数
SETTING_LAST_TOPUP    = 'active_week_last_topup'  # 最近一次补充时间(北京)

TOPUP_MAX_ONCE  = 5     # 单次最多补充
TOPUP_MAX_TOTAL = 10    # 单周累计补充上限

# 周切换时刻:北京时间周六 06:00
# 选这个点是因为美股周五收盘为北京时间周六 04:00~05:00,
# 而 AI 交易窗口(北京 23:30-00:25)对应的是美东周五盘中,
# 两者都已结束,不会出现"周五深夜那笔交易算进新一周"的混乱。
WEEK_ROLL_WEEKDAY = 5             # Monday=0 ... Saturday=5
WEEK_ROLL_HOUR    = 6


# =====================================================================
# 懒初始化守卫
# =====================================================================

_tables_ready = False
_init_lock = threading.Lock()


def _create_tables(conn):
    """在给定连接上执行建表语句。全程 IF NOT EXISTS / INSERT OR IGNORE,
    重复调用安全。"""
    conn.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS trade_quota (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            week_key    TEXT NOT NULL,            -- 交易周起点的北京日期
            traded_at   TEXT NOT NULL,            -- 记录时间(UTC ISO 格式)
            source      TEXT NOT NULL,            -- 'ai' / 'manual' / 'limit_order'
            action      TEXT NOT NULL,            -- 'buy' / 'sell'
            symbol      TEXT,
            exempt      INTEGER NOT NULL DEFAULT 0, -- 1=豁免,不占配额(仍留痕)
            note        TEXT
        )
    ''')
    conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_trade_quota_week
        ON trade_quota (week_key, exempt)
    ''')
    conn.execute(
        'INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)',
        (SETTING_WEEKLY_LIMIT, str(DEFAULT_WEEKLY_LIMIT))
    )
    conn.execute(
        'INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)',
        (SETTING_EXEMPT_STOP, str(DEFAULT_EXEMPT_STOP_ORDERS))
    )
    conn.commit()


def _ensure_tables():
    """确保表已存在。首次调用时建表,之后走内存标志位直接返回。
    线程安全:双重检查 + 锁。"""
    global _tables_ready
    if _tables_ready:
        return
    with _init_lock:
        if _tables_ready:          # 双重检查:等锁期间可能已被其他线程完成
            return
        conn = get_db_conn()
        try:
            _create_tables(conn)
            _tables_ready = True
            logger.info('[TradeFrequency] 配额表已就绪')
        except Exception as e:
            # 不置位标志,下次调用会重试
            logger.error('[TradeFrequency] 建表失败: %s', e)
            raise
        finally:
            conn.close()


def init_tables():
    """创建 settings 与 trade_quota 表,并写入默认设置(仅当不存在时)。
    推荐在 app.py 启动阶段调用一次;即使漏调,各接口也会懒初始化。"""
    _ensure_tables()


# =====================================================================
# 设置读写
# =====================================================================

def _get_setting(db, key, default):
    row = db.execute(
        'SELECT value FROM settings WHERE key = ?', (key,)
    ).fetchone()
    return row[0] if row else default


def _set_setting(db, key, value):
    db.execute(
        'INSERT INTO settings (key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, str(value))
    )


def _clamp(v):
    return max(QUOTA_MIN, min(QUOTA_MAX, int(v)))


def get_pending_limit(db=None):
    """用户设定的额度(下周生效)。这是前端输入框里的那个数字。"""
    _ensure_tables()

    def _q(conn):
        return _clamp(_get_setting(conn, SETTING_WEEKLY_LIMIT, DEFAULT_WEEKLY_LIMIT))

    if db is not None:
        return _q(db)
    conn = get_db_conn()
    try:
        return _q(conn)
    finally:
        conn.close()


def _rollover(conn):
    """惰性周滚动:发现库里记录的周与当前周不一致,就把用户设定的额度
    复制为本周生效额度。

    刻意不用定时线程:服务重启、断电、整周无人访问都不会漏掉这一步,
    也不需要维护"本周是否已重置"的状态标志。任何一次读取都会自愈。
    """
    cur_week = _current_week_key()
    stored   = _get_setting(conn, SETTING_ACTIVE_WEEK, None)
    if stored == cur_week:
        return _clamp(_get_setting(conn, SETTING_ACTIVE_LIMIT, DEFAULT_WEEKLY_LIMIT))

    # 并发首次读取周额度时，进入写事务后复核，不能把已增加的额度再次归零。
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute('BEGIN IMMEDIATE')
        stored = _get_setting(conn, SETTING_ACTIVE_WEEK, None)
        if stored == cur_week:
            limit = _clamp(_get_setting(conn, SETTING_ACTIVE_LIMIT, DEFAULT_WEEKLY_LIMIT))
            conn.commit()
            return limit
    pending = _clamp(_get_setting(conn, SETTING_WEEKLY_LIMIT, DEFAULT_WEEKLY_LIMIT))
    _set_setting(conn, SETTING_ACTIVE_LIMIT, pending)
    _set_setting(conn, SETTING_ACTIVE_WEEK, cur_week)
    # 手动补充的额度不跨周累积,新的一周从基础额度重新开始
    _set_setting(conn, SETTING_ACTIVE_BONUS, 0)
    _set_setting(conn, SETTING_ACTIVE_TOPUPS, 0)
    _set_setting(conn, SETTING_LAST_TOPUP, '')
    if own_tx:
        conn.commit()
    if stored is None:
        logger.info('[TradeFrequency] 首次初始化本周额度 week=%s limit=%d', cur_week, pending)
    else:
        logger.info('[TradeFrequency] 周滚动 %s -> %s,本周额度 %d 次',
                    stored, cur_week, pending)
    return pending


def get_base_limit(db=None):
    """本周的基础额度快照(不含手动补充),会顺带完成周滚动。
    这是用户设定值在本周的冻结版本 —— 中途改设定不影响本周,
    避免出现"用满3次后改成5又能交易"这种模糊状态。"""
    _ensure_tables()
    if db is not None:
        return _rollover(db)
    conn = get_db_conn()
    try:
        return _rollover(conn)
    finally:
        conn.close()


def _get_bonus(conn):
    try:
        return max(0, min(TOPUP_MAX_TOTAL,
                          int(_get_setting(conn, SETTING_ACTIVE_BONUS, 0))))
    except (TypeError, ValueError):
        return 0


def get_week_bonus(db=None):
    """本周已手动补充的额度。"""
    _ensure_tables()
    if db is not None:
        return _get_bonus(db)
    conn = get_db_conn()
    try:
        return _get_bonus(conn)
    finally:
        conn.close()


def get_weekly_limit(db=None):
    """本周实际生效的上限 = 基础额度 + 手动补充。
    can_trade / prompt 文案都以这个值为准。"""
    _ensure_tables()

    def _q(conn):
        return _rollover(conn) + _get_bonus(conn)

    if db is not None:
        return _q(db)
    conn = get_db_conn()
    try:
        return _q(conn)
    finally:
        conn.close()


def is_exempt_enabled(db=None):
    """止损/止盈豁免开关是否开启。"""
    _ensure_tables()
    if db is not None:
        return _get_setting(db, SETTING_EXEMPT_STOP, str(DEFAULT_EXEMPT_STOP_ORDERS)) == '1'
    conn = get_db_conn()
    try:
        return _get_setting(conn, SETTING_EXEMPT_STOP, str(DEFAULT_EXEMPT_STOP_ORDERS)) == '1'
    finally:
        conn.close()


# =====================================================================
# 交易周计算
# =====================================================================

def _week_start_dt(now_utc=None):
    """返回当前交易周的起点(北京时间的 datetime,某个周六 06:00)。"""
    if now_utc is None:
        now_utc = datetime.now(UTC_TZ)
    now_bj = now_utc.astimezone(BJ_TZ)
    # 先整体前移 6 小时,把"周六06:00"这个边界平移成"周六00:00",
    # 之后只需按自然日找最近的周六即可,不用再单独判断时分。
    shifted = now_bj - timedelta(hours=WEEK_ROLL_HOUR)
    back = (shifted.weekday() - WEEK_ROLL_WEEKDAY) % 7
    sat = shifted.date() - timedelta(days=back)
    return datetime(sat.year, sat.month, sat.day, WEEK_ROLL_HOUR, tzinfo=BJ_TZ)


def _current_week_key(now_utc=None):
    """当前交易周标识:该周起点周六的北京日期字符串,如 "2026-09-05"。"""
    return _week_start_dt(now_utc).date().isoformat()


def next_reset_dt(now_utc=None):
    """下一次配额重置时刻(北京时间)。"""
    return _week_start_dt(now_utc) + timedelta(days=7)


# =====================================================================
# 核心接口:计数 / 检查 / 状态
# =====================================================================

def get_week_usage(db=None):
    """本周已消耗的配额次数(不含豁免记录)。"""
    _ensure_tables()
    week_key = _current_week_key()

    def _query(conn):
        row = conn.execute(
            'SELECT COUNT(*) FROM trade_quota WHERE week_key = ? AND exempt = 0',
            (week_key,)
        ).fetchone()
        return row[0]

    if db is not None:
        return _query(db)
    conn = get_db_conn()
    try:
        return _query(conn)
    finally:
        conn.close()


def can_trade(db=None):
    """配额是否还有剩余。auto_trader 在执行买卖前调用。"""
    _ensure_tables()
    if db is not None:
        return get_week_usage(db) < get_weekly_limit(db)
    conn = get_db_conn()
    try:
        return get_week_usage(conn) < get_weekly_limit(conn)
    finally:
        conn.close()


def record_trade(source, action, symbol=None, exempt=False, note=None, db=None):
    """记录一次交易。

    参数:
        source: 'ai' / 'manual' / 'limit_order'
        action: 'buy' / 'sell'
        exempt: True 时不占配额(仍写入表中留痕)
        db:     传入已有连接则复用并由调用者控制提交,
                否则自建连接(后台线程场景)
    """
    _ensure_tables()
    week_key = _current_week_key()
    now_iso = datetime.now(UTC_TZ).isoformat()

    def _insert(conn):
        conn.execute(
            'INSERT INTO trade_quota '
            '(week_key, traded_at, source, action, symbol, exempt, note) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (week_key, now_iso, source, action, symbol,
             1 if exempt else 0, note)
        )

    if db is not None:
        _insert(db)
        return
    conn = get_db_conn()
    try:
        _insert(conn)
        conn.commit()
    finally:
        conn.close()


def quota_status(db=None):
    """返回配额状态字典,供前端徽章与 AI prompt 注入共用。

    返回示例:
        {
            'week_key': '2026-07-20',
            'limit': 3,
            'used': 2,
            'remaining': 1,
            'exhausted': False,
            'exempt_stop_orders': True
        }
    """
    _ensure_tables()

    def _build(conn):
        base    = _rollover(conn)             # 内含周滚动
        bonus   = _get_bonus(conn)
        limit   = base + bonus
        used    = get_week_usage(conn)
        pending = get_pending_limit(conn)
        start   = _week_start_dt()
        nxt     = next_reset_dt()
        try:
            topups = int(_get_setting(conn, SETTING_ACTIVE_TOPUPS, 0))
        except (TypeError, ValueError):
            topups = 0
        return {
            'week_key': _current_week_key(),
            'limit': limit,
            'base_limit': base,
            'bonus': bonus,
            'topup_count': topups,
            'last_topup_bj': _get_setting(conn, SETTING_LAST_TOPUP, '') or None,
            'topup_max_once': TOPUP_MAX_ONCE,
            'topup_remaining': max(0, TOPUP_MAX_TOTAL - bonus),
            'used': used,
            'remaining': max(0, limit - used),
            'exhausted': used >= limit,
            'exempt_stop_orders': is_exempt_enabled(conn),
            # ── 配额编辑相关 ──
            'pending_limit': pending,               # 下周生效值
            'limit_changed': pending != limit,      # 是否有待生效的改动
            'quota_min': QUOTA_MIN,
            'quota_max': QUOTA_MAX,
            'week_start_bj': start.strftime('%Y-%m-%d %H:%M'),
            'next_reset_bj': nxt.strftime('%Y-%m-%d %H:%M'),
            'next_reset_iso': nxt.isoformat(),
        }

    if db is not None:
        return _build(db)
    conn = get_db_conn()
    try:
        return _build(conn)
    finally:
        conn.close()


def quota_prompt_text(db=None):
    """生成注入 AI prompt 的中文配额描述,供 auto_trader 使用。"""
    s = quota_status(db)
    if not s['limit'] or s['exhausted']:
        return "本周没有剩余额度，只可分析，请返回空的 actions 数组。"
    return f"本周已用 {s['used']} 次额度，本次最多可以提出 {s['remaining']} 条动作。"


# =====================================================================
# API 路由
# =====================================================================

@trade_frequency_bp.route('/api/trade_frequency/status', methods=['GET'])
def api_status():
    """前端徽章轮询:本周配额使用情况 + 明细。"""
    _ensure_tables()
    db = get_db()
    status = quota_status(db)
    rows = db.execute(
        'SELECT traded_at, source, action, symbol, exempt, note '
        'FROM trade_quota WHERE week_key = ? ORDER BY traded_at',
        (status['week_key'],)
    ).fetchall()
    status['records'] = [
        {
            'traded_at': r[0], 'source': r[1], 'action': r[2],
            'symbol': r[3], 'exempt': bool(r[4]), 'note': r[5],
        }
        for r in rows
    ]
    return jsonify(status)


@trade_frequency_bp.route('/api/trade_frequency/settings', methods=['POST'])
def api_save_settings():
    """保存设置:{"weekly_limit": 3, "exempt_stop_orders": true}"""
    _ensure_tables()
    data = request.get_json(silent=True) or {}
    db = get_db()

    if 'weekly_limit' in data:
        try:
            limit = int(data['weekly_limit'])
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'weekly_limit 必须是整数'}), 400
        if not QUOTA_MIN <= limit <= QUOTA_MAX:
            return jsonify({
                'ok': False,
                'error': f'weekly_limit 需在 {QUOTA_MIN}~{QUOTA_MAX} 之间'
            }), 400
        # 只改"下周生效值",本周额度快照不动
        _set_setting(db, SETTING_WEEKLY_LIMIT, limit)
        logger.info('[TradeFrequency] 额度设定更新为 %d 次(下周生效)', limit)

    if 'exempt_stop_orders' in data:
        _set_setting(
            db, SETTING_EXEMPT_STOP,
            '1' if data['exempt_stop_orders'] else '0'
        )

    db.commit()
    return jsonify({'ok': True, 'status': quota_status(db)})


@trade_frequency_bp.route('/api/trade_frequency/topup', methods=['POST'])
def api_topup():
    """手动为本周补充 N 次配额:{"count": 2}

    只增加本周可用额度,不修改任何交易记录 —— used 保持真实,
    面板上能同时看到"基础 3 + 补充 2",历史不会被粉饰。
    补充量不跨周累积,周六滚动时自动清零。
    仅管理员可用(viewer 会在 before_request 处被 403 拦下)。
    """
    _ensure_tables()
    data = request.get_json(silent=True) or {}
    try:
        count = int(data.get('count', 0))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'count 必须是整数'}), 400
    if not 1 <= count <= TOPUP_MAX_ONCE:
        return jsonify({
            'ok': False,
            'error': f'单次补充需在 1~{TOPUP_MAX_ONCE} 次之间'
        }), 400

    db = get_db()
    db.execute('BEGIN IMMEDIATE')
    _rollover(db)                     # 先确保处在正确的周
    bonus = _get_bonus(db)
    if bonus + count > TOPUP_MAX_TOTAL:
        return jsonify({
            'ok': False,
            'error': f'本周累计补充上限为 {TOPUP_MAX_TOTAL} 次,当前已补充 {bonus} 次'
        }), 400

    try:
        topups = int(_get_setting(db, SETTING_ACTIVE_TOPUPS, 0))
    except (TypeError, ValueError):
        topups = 0
    now_bj = datetime.now(UTC_TZ).astimezone(BJ_TZ).strftime('%Y-%m-%d %H:%M')

    _set_setting(db, SETTING_ACTIVE_BONUS, bonus + count)
    _set_setting(db, SETTING_ACTIVE_TOPUPS, topups + 1)
    _set_setting(db, SETTING_LAST_TOPUP, now_bj)
    db.commit()

    # 用 WARNING 级别:这是绕过自我约束的操作,日志里应该显眼
    logger.warning(
        '[TradeFrequency] 手动补充配额 +%d 次(本周累计补充 %d 次,第 %d 次操作)',
        count, bonus + count, topups + 1
    )
    return jsonify({'ok': True, 'status': quota_status(db)})
