"""组合快照与交易摘要。只有明确启用时才能将原始备注写入模型输入。"""

import logging
from datetime import datetime, timedelta, timezone

from database import get_db_conn

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
# 1. 近期交易摘要（短期记忆）
# ══════════════════════════════════════════════════════════════════════

def get_recent_trades_summary(n: int = 10, detail_count: int = 4, db=None, *, include_notes=False) -> str:
    """
    返回近期 N 笔交易的文本摘要（按时间从近到远排列）：
      - 最近 detail_count 笔：展开方向/价格/数量/当时理由/事后涨跌
      - 其余笔：压缩为一句统计（多少笔 + 简单提示，不做胜率判断，避免误导）
    没有任何交易历史时返回空字符串。

    "事后涨跌" = (当前价格 - 交易价) / 交易价，不依赖历史成本，可精确计算。
    """
    own_conn = db is None
    db = db or get_db_conn()
    try:
        rows = db.execute(
            "SELECT type, symbol, qty, price, total, fee, note, created_at "
            "FROM transactions WHERE type IN ('buy','sell') ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
        if not rows:
            return ""
        trades = [dict(r) for r in rows]

        symbols = {t['symbol'] for t in trades}
        current_prices = {}
        if symbols:
            placeholders = ','.join('?' * len(symbols))
            price_rows = db.execute(
                f"SELECT symbol, price FROM prices WHERE symbol IN ({placeholders})",
                tuple(symbols)
            ).fetchall()
            current_prices = {r['symbol']: r['price'] for r in price_rows}

        lines = ["【近期交易摘要】（按时间从近到远）"]
        detail = trades[:detail_count]
        rest = trades[detail_count:]

        for t in detail:
            cur = current_prices.get(t['symbol'])
            post_chg = None
            if cur and t['price']:
                post_chg = round((cur - t['price']) / t['price'] * 100, 2)

            reason = (t['note'] or '').replace('[AI]', '').strip() if include_notes else ''
            direction = '买入' if t['type'] == 'buy' else '卖出'

            chg_text = ""
            if post_chg is not None:
                chg_text = f"，至今{'上涨' if post_chg >= 0 else '下跌'}{abs(post_chg)}%"

            line = (
                f"  • {t['created_at'][:10]} {direction} {t['symbol']} "
                f"{t['qty']}股 @${t['price']}{chg_text}"
            )
            if reason:
                line += f"（当时理由：{reason}）"
            lines.append(line)

        if rest:
            lines.append(f"  • 另有 {len(rest)} 笔更早的交易未展开细节")

        return "\n".join(lines)
    finally:
        if own_conn:
            db.close()


# ══════════════════════════════════════════════════════════════════════
# 2. 持仓建仓快照（持仓维度的历史）
# ══════════════════════════════════════════════════════════════════════

def get_position_snapshots(db=None, *, include_notes=False) -> dict:
    """
    返回 {symbol: {entry_date, holding_days, last_buy_date, last_reason}}

    对当前每个持仓，从 transactions 全量历史里反推"本轮持仓"的起点：
    从最早的记录开始模拟持仓数量变化，每次降为 0 之后再次买入，就视为
    "本轮"重新开始计时——这样如果中途清仓过又重新买回，建仓日期会正确
    反映"这一次"而不是很久以前第一次买入的时间。
    """
    own_conn = db is None
    db = db or get_db_conn()
    try:
        holdings = db.execute("SELECT symbol FROM holdings WHERE qty > 0").fetchall()
        result = {}

        for h in holdings:
            sym = h['symbol']
            tx = db.execute(
                "SELECT type, qty, note, created_at FROM transactions "
                "WHERE symbol=? AND type IN ('buy','sell') ORDER BY id ASC", (sym,)
            ).fetchall()

            running_qty = 0
            entry_date = None
            last_buy_reason = None
            last_buy_date = None

            for t in tx:
                if t['type'] == 'buy':
                    if running_qty == 0:
                        entry_date = t['created_at'][:10]   # 本轮持仓起点
                    running_qty += t['qty']
                    last_buy_reason = (t['note'] or '').replace('[AI]', '').strip() if include_notes else None
                    last_buy_date = t['created_at'][:10]
                elif t['type'] == 'sell':
                    running_qty -= t['qty']

            if entry_date:
                try:
                    holding_days = (
                        datetime.now().date() - datetime.strptime(entry_date, '%Y-%m-%d').date()
                    ).days
                except Exception:
                    holding_days = None

                result[sym] = {
                    'entry_date': entry_date,
                    'holding_days': holding_days,
                    'last_buy_date': last_buy_date,
                    'last_reason': last_buy_reason,
                }

        return result
    finally:
        if own_conn:
            db.close()


def format_position_snapshot_line(snapshot: dict) -> str:
    """
    把单个 symbol 的 snapshot dict 格式化成一行文本，供 auto_trader.py
    拼接进现有持仓展示里（追加在每只持仓现有信息之后）。
    snapshot 为 None 或空时返回空字符串。
    """
    if not snapshot:
        return ""
    days = snapshot.get('holding_days')
    days_text = f"已持有{days}天" if days is not None else "持有时长未知"
    reason = snapshot.get('last_reason')
    reason_text = f"，最近一次建仓/加仓理由：{reason}" if reason else ""
    return f"  本轮建仓于 {snapshot.get('entry_date', '—')}，{days_text}{reason_text}"


# ══════════════════════════════════════════════════════════════════════
# 3. 组合宏观统计
# ══════════════════════════════════════════════════════════════════════

def get_portfolio_stats(lookback_days: int = 30, db=None, *, summary=None) -> str:
    """
    返回与收益曲线同口径的累计持仓最大回撤，以及近期实际买卖笔数。
    刻意不计算胜率，理由见文件头部说明。
    """
    own_conn = db is None
    db = db or get_db_conn()
    try:
        if summary is None:
            from features.equity_curve import _curve_payload
            summary = _curve_payload(db)['summary']
        max_dd = summary['max_drawdown_pct']
        cutoff = datetime.now(timezone(timedelta(hours=8))) - timedelta(days=lookback_days)

        trade_count = db.execute(
            "SELECT COUNT(*) c FROM transactions WHERE type IN ('buy','sell') AND created_at >= ?",
            (cutoff.strftime('%Y-%m-%d %H:%M:%S'),)
        ).fetchone()['c']

        lines = ["【组合宏观统计】"]
        if max_dd is not None:
            lines.append(f"  • 建仓以来持仓最大回撤：{max_dd:.2f}%")
        lines.append(f"  • 近{lookback_days}天交易笔数：{trade_count}（买入+卖出合计）")
        return "\n".join(lines)
    finally:
        if own_conn:
            db.close()


# ══════════════════════════════════════════════════════════════════════
# 4. 供 weekly_report.py 复盘使用的明细查询
# ══════════════════════════════════════════════════════════════════════

def get_trades_in_range(start_iso: str, end_iso: str, db=None) -> list[dict]:
    """
    取 [start_iso, end_iso]（created_at 字符串范围，闭区间）内的完整交易明细，
    包含 symbol、price、note，仅供本地查询。
    与 weekly_report.py 现有统计查询使用相同的边界放宽口径，由调用方传入
    已经处理好的 start_iso/end_iso。
    """
    own_conn = db is None
    db = db or get_db_conn()
    try:
        rows = db.execute(
            "SELECT type, symbol, qty, price, total, fee, note, created_at "
            "FROM transactions WHERE type IN ('buy','sell') AND created_at >= ? AND created_at <= ? "
            "ORDER BY id ASC",
            (start_iso, end_iso)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own_conn:
            db.close()
