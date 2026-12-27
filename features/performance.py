"""只读绩效复盘。月度使用存档，风险与贡献使用首页的最新估值。"""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path

from features.market_hours import is_trading_day, CALENDAR_THROUGH


def _last_session(before):
    day = before
    for _ in range(10):
        day -= timedelta(days=1)
        if is_trading_day(day):
            return day.isoformat()
    return None


def monthly_history(points, today):
    """月初沿用前一月的最后交易日。缺端点就留空，绝不把多月合并成一个月。"""
    if not points:
        return []
    base = points[0]
    first = date.fromisoformat(base['date'])
    month = first.replace(day=1)
    stored = {p['date']: p for p in points if not (p.get('is_live') or p.get('is_baseline'))
              and p['date'] <= today.isoformat() and is_trading_day(date.fromisoformat(p['date']))}
    result = []
    while month <= today and month.year <= CALENDAR_THROUGH:
        nxt = (month + timedelta(days=32)).replace(day=1)
        key = month.isoformat()[:7]
        first_month = key == base['date'][:7]
        left = base if first_month else stored.get(_last_session(month))
        final = _last_session(nxt)
        available = [p for d, p in stored.items() if d[:7] == key]
        current = month <= today < nxt
        right = stored.get(final)
        if not right and current and available:
            right = available[-1]
        cell = dict(month=key, inception=first_month, partial=current and final not in stored,
                    start=left['date'] if left else None, end=right['date'] if right else None,
                    manual=any(p and p.get('source') == 'manual' for p in (left, right)),
                    observations=len(available), return_pct=None, pnl=None, spy_pct=None, excess_pp=None)
        if left and right and left['position_index'] > 0:
            ret = (right['position_index'] / left['position_index'] - 1) * 100
            cell.update(return_pct=round(ret, 2), pnl=round(right['position_pnl'] - left['position_pnl'], 2))
            # 首次建仓的合成基点没有同步 SPY，月内不平移基准日期。
            if left.get('spy_close') and right.get('spy_close'):
                spy = (right['spy_close'] / left['spy_close'] - 1) * 100
                cell.update(spy_pct=round(spy, 2), excess_pp=round(ret - spy, 2))
        result.append(cell)
        month = nxt
    return result


def risk_history(points):
    """按持仓指数衡量回撤，保留同日的建仓、快照与最新估值的先后顺序。"""
    path = []
    peak = trough = recovered = None
    worst = high = threshold = 0.
    high_date = None
    for p in points:
        level = p['position_index']
        if level >= high:
            high, high_date = level, p['date']
        loss = 100 * (1 - level / high)
        if loss > worst:
            worst, peak, trough, recovered = loss, high_date, p['date'], None
            threshold = high
        if trough and recovered is None and level >= threshold:
            recovered = p['date']
        path.append(dict(date=p['date'], pct=round(-loss, 4), live=bool(p.get('is_live'))))
    days = (date.fromisoformat(recovered) - date.fromisoformat(trough)).days if recovered else None
    return dict(path=path, peak=peak, trough=trough, recovered=recovered, recovery_days=days,
                current_pct=round(-loss, 2) if path else None,
                worst_pct=round(-worst, 2) if path else None)


def performance_report(db, curve, today):
    from features.ai_attribution import match_ai_trades
    from features.trade_attribution import trade_attribution
    points, summary = curve['snapshots'], curve['summary']
    archived = next((p for p in reversed(points) if not p.get('is_baseline')
                     and not p.get('is_live')), None)
    # 历史缓存可能有抓取时刻却没有行情源时刻。不可由 updated_at 推断。
    from features.quote_rules import quote_time
    marks = db.execute("""
        SELECT p.price, p.quote_ts FROM holdings h
        LEFT JOIN prices p ON p.symbol=h.symbol WHERE h.qty>0
    """) if any(row[1] == 'quote_ts' for row in db.execute('PRAGMA table_info(prices)')) else (
        (None, None) for _ in db.execute('SELECT symbol FROM holdings WHERE qty>0'))
    unverified = sum(quote_time(price, epoch) is None for price, epoch in marks)
    ai, matched = match_ai_trades(db)
    stats = trade_attribution(db, expected_pnl=summary['position_pnl'],
                              source_by_id={i: 'ai' for i in matched})
    sales = stats.pop('sales', [])
    ai['sell_realized'] = None
    if stats['ok'] and ai['sells']:
        ai['sell_realized'] = round(sum(s['realized'] for s in sales if s['id'] in matched), 2)
    return dict(summary=summary, months=monthly_history(points, today),
                risk=risk_history(points), trades=stats, ai=ai,
                unstamped=unverified,
                archived=dict(date=archived['date'],pnl=round(archived['position_pnl'],2),
                              return_pct=round(100*(archived['position_index']-1),2)) if archived else None,
                live=bool(points and points[-1].get('is_live')))


_HEALTH_ISSUES = {'service', 'nginx', 'renewal', 'certificate', 'disk', 'backup',
                  'database', 'calendar', 'snapshot', 'quotes'}


def health_summary(path=Path(__file__).resolve().parents[1] / 'health.json', *, now=None):
    """仅管理员读取固定状态文件，未知字段和具体错误不回显。"""
    try:
        with path.open('rb') as f:
            data = json.loads(f.read(8193))
        if not isinstance(data, dict) or data['version'] != 1:
            raise ValueError()
        stamp = datetime.fromisoformat(data['checked_at'].replace('Z', '+00:00'))
        elapsed = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
        issues = data['issues']
        if not isinstance(issues, list) or not set(issues) <= _HEALTH_ISSUES:
            raise ValueError()
        if not -120 <= elapsed <= 9000:
            issues = [*issues, 'stale']
        days = data.get('certificate_days')
        backup = data.get('backup_date')
        return dict(checked_at=stamp.isoformat(), issues=issues,
                    certificate_days=days if type(days) is int else None,
                    backup_date=date.fromisoformat(backup).isoformat() if backup else None)
    except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError, RecursionError):
        return dict(issues=['unavailable'])
