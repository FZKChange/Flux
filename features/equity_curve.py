"""
features/equity_curve.py — 每日资产快照 & 收益曲线模块
────────────────────────────────────────────────────────
职责:
  - 按交易所当日收盘时间记录一次资产快照，过期报价不作收盘估值
  - 同步记录 SPY 报价，按共同快照比较标普 500 ETF 与持仓净收益
  - 暴露 API 供前端画收益曲线图
  - 后台线程每分钟检查一次，发现收盘事件即触发快照

数据库新增表:
  equity_snapshots (id, date, total_assets, cash, holding_val, sp500_close, created_at)

API:
  GET /api/equity/curve    — 返回全部快照，前端用于画图
  GET /api/equity/summary  — 返回最大回撤、总收益率等统计
  POST /api/equity/snapshot — 手动触发一次快照（调试用）

【本次稳定性修订】
  之前 _init_db() 和 take_snapshot() 用的是 `with sqlite3.connect(DB_PATH) as db:`。
  这是个常见的Python陷阱：sqlite3.Connection 的 with 语句只负责"成功时commit、
  异常时rollback"，并不会调用 close()。长期挂机下，后台线程每天调用 take_snapshot()，
  这些连接对象的关闭完全依赖CPython的引用计数顺手回收，不是显式管理。
  改成统一调用 database.get_db_conn() + 显式 try/finally close()，
  和 auto_trader.py 的处理方式保持一致。
"""

import threading
import time
import logging
from contextlib import closing
from datetime import date

import requests as _requests
from flask import Blueprint, jsonify

from database import INITIAL_CASH, get_db, get_db_conn
from features.market_hours import is_trading_day, market_close_time, now_et
from features.position_returns import benchmark_summary, position_history, spy_price
from features.quote_rules import is_close_quote, refresh_for_close, limit_finnhub

logger = logging.getLogger(__name__)
equity_curve_bp = Blueprint('equity_curve', __name__)

# Finnhub API Key（从 app.py 注入，见 init_equity_curve）
_finnhub_key = None
_spy_evidence = threading.local()


def init_equity_curve(finnhub_api_key: str, *, background=True):
    """
    由 app.py 在启动时调用，注入 Finnhub API Key 并初始化数据库表
    同时启动后台收盘监听线程
    """
    global _finnhub_key
    _finnhub_key = finnhub_api_key
    _init_db()
    try:
        from features.experiments import initialize
        with closing(get_db_conn()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            initialize(db, now_et())
    except Exception as exc:
        logger.error('[experiments] 实验初始化失败，主账户继续运行 %s', type(exc).__name__)
    if not background:
        return
    t = threading.Thread(target=_close_watcher_loop, daemon=True, name="EquityCloseWatcher")
    t.start()
    logger.info('[equity_curve] 收盘监听线程已启动')


def _init_db():
    """初始化 equity_snapshots 表"""
    db = get_db_conn()
    try:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                date         TEXT NOT NULL UNIQUE,   -- 美东日期 YYYY-MM-DD
                total_assets REAL NOT NULL,
                cash         REAL NOT NULL,
                holding_val  REAL NOT NULL,
                sp500_close  REAL,                   -- SPY 收盘价，可为空
                net_deposits REAL NOT NULL DEFAULT 0, -- 截至该快照的累计外部注资
                source       TEXT NOT NULL DEFAULT 'auto', -- 'auto'=收盘自动 / 'manual'=手动
                created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
        ''')
        # 老库迁移：补列 + 回填历史累计充值额
        cols = [r[1] for r in db.execute("PRAGMA table_info(equity_snapshots)").fetchall()]
        if 'net_deposits' not in cols:
            db.execute('ALTER TABLE equity_snapshots ADD COLUMN net_deposits REAL NOT NULL DEFAULT 0')
            db.execute('''
                UPDATE equity_snapshots SET net_deposits = COALESCE((
                    SELECT SUM(t.total) FROM transactions t
                    WHERE t.type = 'deposit'
                      AND date(t.created_at) <= date(equity_snapshots.date)
                ), 0)
            ''')
            logger.warning('[equity_curve] 已补充 net_deposits 列并回填历史充值额')
        if 'source' not in cols:
            db.execute("ALTER TABLE equity_snapshots ADD COLUMN source TEXT NOT NULL DEFAULT 'auto'")
            logger.warning('[equity_curve] 已补充 source 列（历史记录一律标记为 auto）')
        db.commit()
    finally:
        db.close()
    logger.info('[equity_curve] 数据库表初始化完成')


# ─── 快照核心逻辑 ──────────────────────────────────────────────────────────────

def _in_close_window(current) -> bool:
    """只允许在实际收盘后一小时内补采当日估值，不能用今天的持仓补过去的收盘。"""
    day = current.date()
    close = market_close_time(day)
    elapsed = (current.hour - close.hour) * 60 + current.minute - close.minute
    return is_trading_day(day) and 0 <= elapsed < 60


def _has_close_snapshot(day: str) -> bool:
    db = get_db_conn()
    try:
        return db.execute(
            "SELECT 1 FROM equity_snapshots WHERE date=? AND source='auto'", (day,)
        ).fetchone() is not None
    finally:
        db.close()


def take_snapshot(trade_date: str = None, force: bool = False) -> dict | None:
    """
    记录一次资产快照。**每个交易日至多保留一条**，date 恒为 YYYY-MM-DD。

    force=True 表示手动触发。优先级规则（收盘价永远优于盘中价）：

        当日已有        自动快照写入      手动快照写入
        ─────────────────────────────────────────────
        无记录          插入              插入
        手动快照        覆盖              覆盖（刷新）
        自动快照        跳过              拒绝

    这样白天点"立即快照"能看到即时净值，等收盘自动快照跑完会把它
    替换成真正的收盘价；而已经落定的收盘数据不会被盘中价污染。

    同一交易日的重复记录会增加收益计算区间，因此按日期去重。

    返回快照数据字典；被跳过或拒绝时返回 None。
    """
    current = now_et()
    trade_date = trade_date[:10] if trade_date else current.date().isoformat()
    day = date.fromisoformat(trade_date)
    if day != current.date() or (not force and not _in_close_window(current)):
        return None
    src = 'manual' if force else 'auto'

    # 网络查询放在写事务之前，避免等待行情时占住交易写锁。
    if not force:
        refresh_for_close()
    _spy_evidence.epoch = None
    sp500_close = _fetch_spy_price(day)
    db = get_db_conn()
    try:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute(
            "SELECT id, source FROM equity_snapshots WHERE date = ?",
            (trade_date,)
        ).fetchone()
        if existing:
            old_src = existing['source'] if 'source' in existing.keys() else 'auto'
            if old_src == 'auto':
                if force:
                    logger.info(f'[equity_curve] {trade_date} 已有收盘快照，'
                                f'手动快照不覆盖')
                else:
                    logger.info(f'[equity_curve] {trade_date} 快照已存在，跳过')
                return None
            logger.info(f'[equity_curve] {trade_date} 覆盖此前的手动快照'
                        f'（新来源={src}）')

        # 读取当前账户状态
        account = db.execute('SELECT cash FROM account WHERE id=1').fetchone()
        cash = account['cash'] if account else INITIAL_CASH

        holdings = db.execute("""
            SELECT h.symbol, h.qty, h.avg_cost, p.price, p.quote_ts
            FROM holdings h LEFT JOIN prices p ON p.symbol=h.symbol WHERE h.qty > 0
        """).fetchall()
        holding_val = 0.0
        for h in holdings:
            # 自动快照要求每只股票都有同一交易日的收盘附近报价。
            # 任意一只不合格都保留原快照，等待下一轮，不把成本算作收盘价。
            if not force and not is_close_quote(h['price'], h['quote_ts'], day):
                logger.warning('[equity_curve] %s 持仓收盘报价不完整，暂缓快照', trade_date)
                return None
            cur = h['price'] or h['avg_cost']  # 成本价兜底仅用于手动快照
            holding_val += cur * h['qty']

        # 加上冻结现金（限价买入挂单冻结的部分也算总资产）
        frozen = db.execute(
            "SELECT COALESCE(SUM(frozen_cash), 0) as total FROM pending_orders "
            "WHERE status='pending'"
        ).fetchone()
        frozen_cash = frozen['total'] if frozen else 0.0

        total_assets = cash + holding_val + frozen_cash

        # 累计外部注资：用于剔除充值对收益率的干扰
        dep = db.execute(
            "SELECT COALESCE(SUM(total), 0) AS d FROM transactions WHERE type='deposit'"
        ).fetchone()
        net_deposits = dep['d'] if dep else 0.0

        # 快照被更新时，截止时间也要刷新，避免错配盘中成交。
        if existing:
            db.execute(
                'UPDATE equity_snapshots SET total_assets=?, cash=?, holding_val=?, '
                "sp500_close=?, net_deposits=?, source=?, created_at=datetime('now','localtime') WHERE id=?",
                (total_assets, cash, holding_val, sp500_close,
                 net_deposits, src, existing['id'])
            )
        else:
            db.execute(
                'INSERT INTO equity_snapshots '
                '(date, total_assets, cash, holding_val, sp500_close, net_deposits, source) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (trade_date, total_assets, cash, holding_val,
                 sp500_close, net_deposits, src)
            )
        if not force:
            try:
                from features.market_quality import record_evidence
                record_evidence(db, trade_date, holdings, sp500_close, _spy_evidence.epoch)
            except Exception as exc:
                logger.warning('[quality] 收盘报价证据未保存 %s', type(exc).__name__)
            try:
                from features.experiments import on_close
                on_close(db, trade_date, sp500_close)
            except Exception as exc:
                logger.error('[experiments] 对照记录不可用 %s', type(exc).__name__)
        db.commit()

        snapshot = {
            'date':         trade_date,
            'total_assets': round(total_assets, 2),
            'cash':         round(cash, 2),
            'holding_val':  round(holding_val, 2),
            'sp500_close':  round(sp500_close, 2) if sp500_close else None,
            'net_deposits': round(net_deposits, 2),
            'source':       src,
        }
        mode_str = '手动' if force else '自动'
        logger.info('[equity_curve] %s快照已记录 %s，SPY 有效=%s',
                    mode_str, trade_date, sp500_close is not None)
        return snapshot
    finally:
        db.close()


def _fetch_close_quote(symbol):
    if not _finnhub_key:
        return None
    try:
        limit_finnhub()
        r = _requests.get(
            'https://finnhub.io/api/v1/quote',
            params={'symbol': symbol},
            headers={'X-Finnhub-Token': _finnhub_key},
            timeout=8, allow_redirects=False,
        )
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.warning('[equity_curve] 收盘行情抓取失败 %s', type(e).__name__)
    return None


def _fetch_spy_price(day: date) -> float | None:
    """基准与持仓使用同一时段。服务端收到响应的时间不能用作报价时间。"""
    quote = _fetch_close_quote('SPY')
    if isinstance(quote, dict) and is_close_quote(quote.get('c'), quote.get('t'), day):
        _spy_evidence.epoch = int(quote['t'])
        return spy_price(quote['c'])
    return None


# ─── 后台收盘监听线程 ──────────────────────────────────────────────────────────

def _close_watcher_loop():
    """每分钟检查一次，重启后先查数据库，只有实际落库才标记成功。"""
    completed = None
    pending = None

    while True:
        try:
            current = now_et()
            today_et = current.date().isoformat()
            if completed != today_et and _in_close_window(current):
                pending = today_et
                if _has_close_snapshot(today_et) or take_snapshot(today_et):
                    completed = today_et
                    pending = None
                    if _finnhub_key:
                        from features.experiment_tracking import track_sold
                        track_sold(current.date(), _fetch_close_quote)
            elif pending:
                logger.error('[equity_curve] %s 收盘快照未完成，请核对报价及缺口', pending)
                pending = None
        except Exception as e:
            logger.error('[equity_curve] 收盘监听出错 %s', type(e).__name__)

        time.sleep(60)  # 每分钟检查一次


# ─── 统计计算 ──────────────────────────────────────────────────────────────────

def _performance(db, holding_val):
    rows, meta = position_history(db, INITIAL_CASH, live_holding=holding_val,
                                  live_date=now_et().date().isoformat())
    if meta['inception']:
        rows = [row for row in rows if row['date'] >= meta['inception']]
    else:
        rows = []
    return rows, meta


def live_position_metrics(db, holding_val):
    """与曲线共享同一条流水和估值路径，返回累计净盈亏、持仓净收益率。"""
    rows, _ = _performance(db, holding_val)
    if not rows:
        return 0., None
    return rows[-1]['position_pnl'], round((rows[-1]['position_index'] - 1) * 100, 2)


def _curve_payload(db):
    # 保证持仓、报价、流水和历史快照来自同一 SQLite 读视图。
    if not db.in_transaction:
        db.execute('BEGIN')
    holding = db.execute("""
        SELECT COALESCE(SUM(h.qty * COALESCE(NULLIF(p.price, 0), h.avg_cost)), 0)
        FROM holdings h LEFT JOIN prices p ON p.symbol=h.symbol WHERE h.qty>0
    """).fetchone()[0]
    rows, meta = _performance(db, holding)
    points = []
    peak, drawdown = 1., 0.
    if rows:
        points.append(dict(date=meta['inception'], is_baseline=True,
                           position_index=1., position_pnl=0., spy_close=None))
    for row in rows:
        index = row['position_index']
        peak = max(peak, index)
        drawdown = max(drawdown, 1 - index / peak)
        points.append(dict(date=row['date'], position_index=index,
                           position_pnl=round(row['position_pnl'], 6),
                           source=row.get('source'),
                           spy_close=None if row.get('is_live') else spy_price(row.get('sp500_close')),
                           is_live=row.get('is_live', False)))
    rate = round((rows[-1]['position_index'] - 1) * 100, 2) if rows else None
    summary = dict(
        **meta, first_date=meta['inception'], last_date=rows[-1]['date'] if rows else None,
        position_return_pct=rate, total_return_pct=rate,
        position_pnl=round(rows[-1]['position_pnl'], 2) if rows else 0.,
        max_drawdown_pct=round(drawdown * 100, 2) if rows else None,
        snapshot_count=sum(not row.get('is_live') for row in rows),
        benchmark=benchmark_summary(rows),
    )
    return dict(snapshots=points, summary=summary)


@equity_curve_bp.route('/api/equity/curve')
def api_equity_curve():
    return jsonify(_curve_payload(get_db()))


@equity_curve_bp.route('/api/equity/summary')
def api_equity_summary():
    return jsonify(_curve_payload(get_db())['summary'])


@equity_curve_bp.route('/api/equity/performance')
def api_equity_performance():
    from features.performance import performance_report
    db = get_db()
    # _curve_payload 开启读事务，所有模块共享同一份账户视图。
    payload = performance_report(db, _curve_payload(db), now_et().date())
    return jsonify(payload), 200, {'Cache-Control': 'private, no-store'}


@equity_curve_bp.route('/api/equity/decisions')
def api_equity_decisions():
    """只在打开复盘页面时计算，绝不触发新的 AI 任务。"""
    from features.strategy_review import decision_report
    return jsonify(decision_report(get_db())), 200, {'Cache-Control': 'private, no-store'}


@equity_curve_bp.route('/api/equity/data-quality')
def api_data_quality():
    """只展示独立核价账本。页面刷新不调用行情或执行写入。"""
    from features.market_quality import report
    return jsonify(report(get_db(), now_et())), 200, {'Cache-Control': 'private, no-store'}


@equity_curve_bp.route('/api/equity/experiments')
def api_equity_experiments():
    from features.experiments import report
    return jsonify(report(get_db(), now_et())), 200, {'Cache-Control': 'private, no-store'}


@equity_curve_bp.route('/api/equity/snapshot', methods=['POST'])
def api_manual_snapshot():
    """
    POST /api/equity/snapshot
    刷新当日手动快照，已有收盘快照时跳过。
    """
    snapshot = take_snapshot(force=True)
    if snapshot:
        return jsonify({'ok': True, 'snapshot': snapshot})
    return jsonify({
        'ok': False,
        'message': '当日已有收盘快照，不再覆盖（收盘价优先于盘中价）'
    })
