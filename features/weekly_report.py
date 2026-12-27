"""
features/weekly_report.py — 收益周报模块
────────────────────────────────────────────────────────
职责:
  - 每周最后一个交易日收盘后，自动生成本周完整周报（聚合 equity_snapshots /
    transactions / ai_trade_logs），写入数据库 + 落地一份 Markdown 文件到
    项目目录下的 reports/ 文件夹
  - 提供手动触发接口，随时生成"本周至今"的中途快照版周报（is_partial=1）
  - 前端通过 API 获取最近一期/历史周报列表

数据库新增表:
  weekly_reports (week_start, week_end, 各项收益/交易/AI触发统计, report_text, file_path, is_partial)

API:
  GET  /api/report/weekly/latest    — 最近一期周报（无论完整版还是中途版）
  GET  /api/report/weekly           — 历史周报列表（默认最近12期）
  POST /api/report/weekly/generate  — 手动触发生成（本周已结束则生成完整版，否则生成中途版）

  交易和 AI 统计从美东周一零点起，截止实际收盘或中途快照。
  收益和回撤与收益曲线共用校准后的持仓指数。
  历史周报只在读取时重算指标、统计和文本，保留原始归档。
"""

import logging
import os
import threading
import time
from datetime import datetime, date, timedelta

from flask import Blueprint, jsonify, request

from database import DB_PATH, get_db, get_db_conn
from features.market_hours import et_to_cn, is_trading_day, market_close_time, now_et
from features.position_returns import compare_spy, position_history

logger = logging.getLogger(__name__)
weekly_report_bp = Blueprint('weekly_report', __name__)

# 报告文件统一落在项目根目录下的 reports/ 文件夹（跟 DB_PATH 同级，路径稳定不依赖cwd）
PROJECT_ROOT = os.path.dirname(DB_PATH)
REPORTS_DIR  = os.path.join(PROJECT_ROOT, 'reports')


def init_weekly_report(*, background=True):
    """由 app.py 在启动时调用：初始化数据库表 + 启动后台周报监听线程"""
    _init_db()
    if not background:
        return
    os.makedirs(REPORTS_DIR, exist_ok=True)
    t = threading.Thread(target=_weekly_watcher_loop, daemon=True, name="WeeklyReportWatcher")
    t.start()
    logger.info('[WeeklyReport] 周报监听线程已启动')


def _init_db():
    db = get_db_conn()
    try:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS weekly_reports (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start         TEXT NOT NULL UNIQUE,   -- 本周周一 YYYY-MM-DD（美东日期）
                week_end           TEXT NOT NULL,           -- 覆盖到的最后一个交易日 YYYY-MM-DD
                total_return_pct   REAL,
                sp500_return_pct   REAL,
                excess_return_pct  REAL,
                max_drawdown_pct   REAL,
                start_assets       REAL,
                end_assets         REAL,
                trade_count        INTEGER DEFAULT 0,
                buy_count          INTEGER DEFAULT 0,
                sell_count         INTEGER DEFAULT 0,
                total_fees         REAL DEFAULT 0,
                ai_trigger_count   INTEGER DEFAULT 0,
                ai_executed_count  INTEGER DEFAULT 0,
                report_text        TEXT,
                file_path          TEXT,
                is_partial         INTEGER DEFAULT 0,       -- 1=本周进行中的中途快照，0=完整周报
                created_at         TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
        ''')
        db.commit()
    finally:
        db.close()
    logger.info('[WeeklyReport] 数据库表初始化完成')


# ─── 核心生成逻辑 ──────────────────────────────────────────────────────────────

def _closed_week_end(current_et: datetime) -> date | None:
    """本周已收盘才返回最后交易日。收盘后及周末仍可等待快照或补跑。"""
    today = current_et.date()
    monday = today - timedelta(days=today.weekday())
    for offset in range(4, -1, -1):
        day = monday + timedelta(days=offset)
        if is_trading_day(day):
            if today > day or (today == day and current_et.time() >= market_close_time(day)):
                return day
            break
    return None


def _week_performance(history: list, start: str, end: str, partial: bool) -> dict:
    """期初取本周之前最后一条指数。首周以 1 为基准，首日盈亏也计入。"""
    baseline = next((r for r in reversed(history) if r['date'] < start), None)
    days = [r for r in history if start <= r['date'] <= end]
    result = {
        'baseline_date': baseline['date'] if baseline else None,
        'start_assets': round(baseline['total_assets'], 2) if baseline else None,
        'end_assets': None, 'total_return_pct': None, 'max_drawdown_pct': None,
        'sp500_return_pct': None, 'excess_return_pct': None,
    }
    # 完整周报不能拿前日或当日盘中快照冒充期末收盘价。
    if not days or days[-1]['date'] != end or (not partial and days[-1].get('source') == 'manual'):
        return result

    last = days[-1]
    result['end_assets'] = round(last['total_assets'], 2)
    base = baseline['position_index'] if baseline else 1.0
    if base > 0:
        result['total_return_pct'] = round((last['position_index'] / base - 1) * 100, 2)
        peak = base
        drawdown = 0.0
        for row in days:
            value = row['position_index']
            peak = max(peak, value)
            drawdown = max(drawdown, (peak - value) / peak)
        result['max_drawdown_pct'] = round(drawdown * 100, 2)

    # 缺少同区间的标普期初或期末报价时，不计算相对收益。
    comparison = compare_spy(baseline, last)
    if comparison:
        result['sp500_return_pct'] = comparison['price_return_pct']
        # 保留旧 API 字段名，数值单位为百分点。
        result['excess_return_pct'] = comparison['excess_pp']
    return result


def _week_activity(db, history: list, start: date, end: date, partial: bool) -> dict:
    """将美东半开区间换算为账本的北京时间，充值不参与成交数或费用。"""
    first = et_to_cn(datetime.combine(start, datetime.min.time())).replace(tzinfo=None)
    stop = et_to_cn(datetime.combine(end, market_close_time(end))).replace(tzinfo=None)
    if partial:
        last = next((r for r in reversed(history) if r['date'] == end.isoformat()), None)
        if last and last.get('source') == 'manual':
            # 流水和快照都精确到秒。中途版须包含快照记录当秒的成交。
            stop = min(stop, datetime.fromisoformat(last['created_at']) + timedelta(seconds=1))
    bounds = (first.isoformat(' '), stop.isoformat(' '))
    tx = db.execute("""
        SELECT COUNT(*) AS trade_count, COUNT(CASE WHEN type='buy' THEN 1 END) AS buy_count,
               COUNT(CASE WHEN type='sell' THEN 1 END) AS sell_count,
               COALESCE(SUM(fee), 0) AS total_fees
        FROM transactions WHERE type IN ('buy','sell') AND created_at >= ? AND created_at < ?
    """, bounds).fetchone()
    ai = db.execute("""
        SELECT COUNT(*) AS ai_trigger_count,
               COUNT(CASE WHEN status IN ('success','partial')
                           AND REPLACE(TRIM(actions_taken),' ','') NOT IN ('','[]','null')
                          THEN 1 END) AS ai_executed_count
        FROM ai_trade_logs WHERE triggered_at >= ? AND triggered_at < ?
    """, bounds).fetchone()
    return {**dict(tx), **dict(ai), 'total_fees': round(tx['total_fees'], 2)}


def _recalibrated_report(row, history: list, db) -> dict:
    """在同一个读视图中计算，保留原归档和生成时间。"""
    report = dict(row)
    report.update(_week_performance(history, report['week_start'], report['week_end'], report['is_partial']))
    report.update(_week_activity(db, history, date.fromisoformat(report['week_start']),
                                 date.fromisoformat(report['week_end']), report['is_partial']))
    report['report_text'] = _format_report_text(report)
    return report


def _format_report_text(r: dict) -> str:
    status = "（中途周报，数据截至最近快照）" if r['is_partial'] else "（本周已收盘，完整周报）"
    if r['end_assets'] is None:
        status = "（缺少期末有效快照，暂无本周收益和回撤）"
    generated_at = r.get('created_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    def _pct(v):
        return f"{v}%" if v is not None else "暂无数据"

    def _money(v):
        return f"${v:,.2f}" if v is not None else "暂无数据"

    excess = r['excess_return_pct']
    excess_label = f"{excess:+.2f} 个百分点" if excess is not None else "暂无数据"

    lines = [
        f"# 周报 {r['week_start']} ~ {r['week_end']} {status}",
        "",
        f"- 收益基准日 {r.get('baseline_date') or '初次建仓'}",
        f"- 期初总资产：{_money(r['start_assets'])}",
        f"- 期末总资产：{_money(r['end_assets'])}",
        f"- 本周持仓收益率（不含现金和充值）：{_pct(r['total_return_pct'])}",
        f"- 标普 500 ETF（SPY）同期价格涨跌 {_pct(r['sp500_return_pct'])}",
        f"- 持仓相对 SPY 的超额收益 {excess_label}",
        f"- 本周持仓最大回撤：{_pct(r['max_drawdown_pct'])}",
        "",
        "## 交易统计",
        f"- 买入 {r['buy_count']} 笔，卖出 {r['sell_count']} 笔，共 {r['trade_count']} 笔",
        f"- 累计手续费：{_money(r['total_fees'])}",
        "",
        "## AI 决策统计",
        f"- 本周触发分析 {r['ai_trigger_count']} 次，成功执行 {r['ai_executed_count']} 次",
        "",
        f"_生成时间：{generated_at}_",
    ]
    return "\n".join(lines)


def _generate_report(week_start: date, week_end: date, is_partial: bool) -> dict | None:
    """
    生成 [week_start, week_end] 区间的周报，写入数据库（按 week_start 覆盖更新）
    并落地一份 Markdown 文件。返回报告字典；没有任何可用数据时返回 None。
    """
    db = get_db_conn()
    try:
        # 与账户重置互斥，避免清空账户后旧周报被写回。这里没有外部行情请求。
        db.execute('BEGIN IMMEDIATE')
        history, _ = position_history(db)
        archived = db.execute(
            "SELECT * FROM weekly_reports WHERE week_start=? AND is_partial=0",
            (week_start.isoformat(),)
        ).fetchone()
        if archived:
            # 服务重启或重复点击生成时，保留原始归档。
            return _recalibrated_report(archived, history, db)

        if is_partial:
            # 盘中尚未拍照时，中途周报的日期也应与实际观察点一致。
            latest = next((r for r in reversed(history)
                           if week_start.isoformat() <= r['date'] <= week_end.isoformat()), None)
            if not latest:
                return None
            week_end = date.fromisoformat(latest['date'])

        performance = _week_performance(history, week_start.isoformat(), week_end.isoformat(), is_partial)
        if performance['end_assets'] is None:
            return None  # 等待收盘快照提交，下轮重试，不覆盖中途版。

        report = {
            'week_start': week_start.isoformat(),
            'week_end':   week_end.isoformat(),
            **performance,
            **_week_activity(db, history, week_start, week_end, is_partial),
            'is_partial': 1 if is_partial else 0,
        }
        report['report_text'] = _format_report_text(report)

        # 同周重置后，新账户另存周报，旧 Markdown 永久保留。
        suffix = ''
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_archives'").fetchone():
            archive_id = db.execute('SELECT MAX(id) FROM account_archives').fetchone()[0]
            if archive_id:
                suffix = f'_after_{archive_id}'
        fname = f"weekly_{report['week_start']}_to_{report['week_end']}{suffix}.md"
        fpath = os.path.join(REPORTS_DIR, fname)
        with open(fpath, 'w', encoding='utf-8') as f:
            f.write(report['report_text'])
        report['file_path'] = fpath

        # 写入数据库：同一 week_start 覆盖更新（中途版多次刷新 / 最终版收官覆盖中途版）
        db.execute('''
            INSERT INTO weekly_reports
                (week_start, week_end, total_return_pct, sp500_return_pct, excess_return_pct,
                 max_drawdown_pct, start_assets, end_assets, trade_count, buy_count, sell_count,
                 total_fees, ai_trigger_count, ai_executed_count, report_text, file_path, is_partial)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(week_start) DO UPDATE SET
                week_end          = excluded.week_end,
                total_return_pct  = excluded.total_return_pct,
                sp500_return_pct  = excluded.sp500_return_pct,
                excess_return_pct = excluded.excess_return_pct,
                max_drawdown_pct  = excluded.max_drawdown_pct,
                start_assets      = excluded.start_assets,
                end_assets        = excluded.end_assets,
                trade_count       = excluded.trade_count,
                buy_count         = excluded.buy_count,
                sell_count        = excluded.sell_count,
                total_fees        = excluded.total_fees,
                ai_trigger_count  = excluded.ai_trigger_count,
                ai_executed_count = excluded.ai_executed_count,
                report_text       = excluded.report_text,
                file_path         = excluded.file_path,
                is_partial        = excluded.is_partial,
                created_at        = excluded.created_at
        ''', (
            report['week_start'], report['week_end'], report['total_return_pct'], report['sp500_return_pct'],
            report['excess_return_pct'], report['max_drawdown_pct'], report['start_assets'], report['end_assets'],
            report['trade_count'], report['buy_count'], report['sell_count'],
            report['total_fees'], report['ai_trigger_count'], report['ai_executed_count'],
            report['report_text'], fpath, report['is_partial']
        ))
        db.commit()

        logger.info(
            f"[WeeklyReport] {'中途' if is_partial else '完整'}周报已生成: "
            f"{report['week_start']} ~ {report['week_end']}"
        )
        return report
    finally:
        db.close()


# ─── 后台监听线程 ──────────────────────────────────────────────────────────────

def _weekly_watcher_loop():
    """
    从本周最后一次收盘起每分钟尝试一次，直到收盘快照落库且周报已归档。
    不依赖两个线程能在收盘同一分钟内按正确顺序执行。
    """
    _already_done_week = None
    while True:
        try:
            week_end = _closed_week_end(now_et())
            if week_end:
                week_start = week_end - timedelta(days=week_end.weekday())
                if _already_done_week != week_start:
                    result = _generate_report(week_start, week_end, is_partial=False)
                    if result is not None:
                        _already_done_week = week_start
        except Exception as e:
            logger.error('[WeeklyReport] 周报生成异常 %s', type(e).__name__)
        time.sleep(60)


# ─── API 路由 ──────────────────────────────────────────────────────────────────

def _api_report(report):
    """周报归档路径仅供本机使用。"""
    return {k: v for k, v in report.items() if k != 'file_path'}


@weekly_report_bp.route('/api/report/weekly/latest')
def api_weekly_latest():
    """GET /api/report/weekly/latest — 最近一期周报（完整版或中途版皆可）"""
    db = get_db()
    if not db.in_transaction:
        db.execute('BEGIN')
    row = db.execute('SELECT * FROM weekly_reports ORDER BY week_start DESC LIMIT 1').fetchone()
    if not row:
        return jsonify({'ok': False, 'message': '暂无周报数据'})
    history, _ = position_history(db)
    return jsonify({'ok': True, 'report': _api_report(_recalibrated_report(row, history, db))})


@weekly_report_bp.route('/api/report/weekly')
def api_weekly_list():
    """GET /api/report/weekly?limit=12 — 历史周报列表"""
    limit = request.args.get('limit', 12, type=int)
    db = get_db()
    if not db.in_transaction:
        db.execute('BEGIN')
    rows = db.execute(
        'SELECT * FROM weekly_reports ORDER BY week_start DESC LIMIT ?', (limit,)
    ).fetchall()
    history, _ = position_history(db)
    return jsonify({'reports': [_api_report(_recalibrated_report(r, history, db)) for r in rows]})


@weekly_report_bp.route('/api/report/weekly/generate', methods=['POST'])
def api_weekly_generate():
    """
    POST /api/report/weekly/generate
    手动触发：生成"本周至今"的周报。
    本周已收盘时等待最后交易日的自动快照，否则生成中途版（is_partial=1）。
    """
    current_et = now_et()
    today_et = current_et.date()
    week_start = today_et - timedelta(days=today_et.weekday())
    week_end = _closed_week_end(current_et)

    report = _generate_report(week_start, week_end or today_et, is_partial=week_end is None)
    if report:
        return jsonify({'ok': True, 'report': _api_report(report)})
    if week_end:
        return jsonify({'ok': False, 'message': '本周最后交易日的收盘快照尚不可用，暂不能生成完整周报'})
    return jsonify({'ok': False, 'message': '本周暂无任何资产快照数据，无法生成周报'})
