"""日终核价只读回放。旧快照与实际收盘各自使用正确的流水截止位置。

日期均为美东交易日，历史无时区流水为北京时间。未复权日线仅用于估值。
缺快照、缺任一持仓价格或旧余额无法核对时，两条指数都不在该日落点。
"""
from bisect import bisect_right
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from math import fsum, isfinite
from statistics import median
from zoneinfo import ZoneInfo

from database import INITIAL_CASH
from features.market_hours import is_market_open, is_trading_day, market_close_time
from features.position_returns import _advance, _ledger, _matching_prefix, compare_spy

_ET = ZoneInfo('America/New_York')
_BJ = timezone(timedelta(hours=8))


def _stamp(value):
    # 无时区的旧账本时间按北京时间解释，带偏移的时间则尊重原偏移。
    if not isinstance(value, str) or len(value) < 19:
        raise ValueError('缺少有效流水时间')
    at = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if at.tzinfo is None:
        at = at.replace(tzinfo=_BJ)
    return at.astimezone(_BJ)


def _as_day(value):
    if isinstance(value, datetime):
        return (value.astimezone(_ET) if value.tzinfo else value).date()
    return value if isinstance(value, date) else date.fromisoformat(value)


def _close(day):
    return datetime.combine(day, market_close_time(day), _ET).astimezone(_BJ)


def _prior_session(day):
    for n in range(1, 12):
        earlier = day - timedelta(days=n)
        if is_trading_day(earlier):
            return earlier.isoformat()
    return None


def _rows(cursor):
    fields = [item[0] for item in cursor.description]
    for row in cursor:
        yield dict(zip(fields, row))


@contextmanager
def _view(db):
    # 只在自己创建的读事务上结束视图，保留调用方已有的事务。
    own = not db.in_transaction
    if own:
        db.execute('BEGIN')
    try:
        yield
    finally:
        if own:
            db.rollback()


def _read(db, through):
    end = _as_day(through) if through is not None else None
    snapshots, excluded = {}, set()
    with _view(db):
        for row in _rows(db.execute("""
                SELECT date, source, created_at, total_assets, holding_val
                FROM equity_snapshots ORDER BY date, created_at DESC, id DESC""")):
            try:
                day = date.fromisoformat(row['date'][:10])
            except (ValueError, TypeError):
                continue
            if end and day > end:
                continue
            if row['source'] != 'auto' or len(row['date']) != 10 or not is_trading_day(day):
                excluded.add(day)
                continue
            snapshots.setdefault(day, row)
        tx = list(_rows(db.execute("""
            SELECT id, type, symbol, qty, total, fee, created_at FROM transactions ORDER BY id""")))
    times, inventory = [], [{}]
    for t in tx:
        at = _stamp(t['created_at'])
        if times and at < times[-1]:
            raise ValueError('流水时间与记账次序冲突')
        times.append(at)
        t['created_at'] = at.replace(tzinfo=None).isoformat(' ')
        held = inventory[-1].copy()
        if t['type'] in ('buy', 'sell'):
            symbol, qty = t['symbol'], t['qty']
            if not symbol or type(qty) is not int or qty <= 0:
                raise ValueError('成交标的或数量异常')
            held[symbol] = held.get(symbol, 0) + (qty if t['type'] == 'buy' else -qty)
            if held[symbol] < 0:
                raise ValueError('成交记录导致负持仓')
            if not held[symbol]:
                del held[symbol]
        elif t['type'] != 'deposit':
            raise ValueError('未知流水类别')
        inventory.append(held)
    return tx, times, inventory, snapshots, len(excluded - snapshots.keys())


def required_by_day(db, through=None):
    """按实际收盘持仓列出每个自动快照日需要的标的。SPY 独立作为基准。"""
    _, times, inventory, snapshots, _ = _read(db, through)
    return {d.isoformat(): set(inventory[bisect_right(times, _close(d))]) | {'SPY'}
            for d in snapshots}


def required_symbols(db, through=None):
    """最近一个已存自动快照日的核价集合，不重新抓取所有已卖出的标的。"""
    by_day = required_by_day(db, through)
    return by_day[max(by_day)] if by_day else set()


def _price(prices, symbol, day):
    bars = prices.get(symbol)
    value = bars.get(day) if isinstance(bars, dict) else None
    if type(value) in (int, float) and 1e-50 < value < 1e50 and isfinite(value):
        return value
    return None


def _value(held, prices, day):
    marks = {s: _price(prices, s, day) for s in held}
    missing = sorted(s for s in marks if marks[s] is None)
    return (None if missing else fsum(q * marks[s] for s, q in held.items())), missing


class _Curve:
    def __init__(self):
        self.stop = 0
        self.opening = self.drawdown = 0.
        self.index = self.peak = 1.

    def append(self, states, stop, value):
        # 与收益页共用扣费、出入金剔除和跨清仓分段规则。
        self.index = _advance(states, self.stop, stop, self.opening, value, self.index)
        self.opening, self.stop = value, stop
        self.peak = max(self.peak, self.index)
        self.drawdown = min(self.drawdown, self.index / self.peak - 1)
        if not isfinite(self.index):
            raise ValueError('持仓指数无法核算')
        return (round((self.index - 1) * 100, 4),
                round(value + states[stop].sales - states[stop].purchases, 2))


def _empty(day):
    return dict(day=day, original_value=None, corrected_value=None, aligned=None,
                original_pct=None, corrected_pct=None, original_pnl=None, corrected_pnl=None,
                delta=None, total_delta=None, prior_match=None, spy_pct=None,
                original_cash=None, corrected_cash=None, reason='', missing=[],
                timing_adjusted=False, off_hours_trades=0)


def _calendar(snapshots, through):
    if snapshots:
        start = min(snapshots)
        end = _as_day(through) if through is not None else max(snapshots)
        for n in range((end - start).days + 1):
            day = start + timedelta(days=n)
            if is_trading_day(day):
                yield day


def build_valuation(db, prices, *, through=None):
    """同日对照。delta 仅在股数相同时给出，total_delta 包含盘中数量变化。"""
    tx, times, inventory, snapshots, excluded = _read(db, through)
    states = _ledger(tx, INITIAL_CASH)
    stamps = [t['created_at'] for t in tx]
    outside = [0]
    for trade, at in zip(tx, times):
        outside.append(outside[-1] + int(trade['type'] != 'deposit' and not is_market_open(at)))
    balances = {
        old: sorted((s.cash + (s.legacy_delta if old else 0.), i) for i, s in enumerate(states))
        for old in (False, True)
    }
    original, corrected = _Curve(), _Curve()
    points, gaps, paired, warnings = [], [], [], []
    old_stop = close_stop = unmatched = missing_prices = missing_spy = 0
    anchor = anchor_day = None
    first_common = last_common = None
    for day in _calendar(snapshots, through):
        key = day.isoformat()
        p = _empty(key)
        points.append(p)
        close_stop = bisect_right(times, _close(day))
        row = snapshots.get(day)
        if row is None:
            p['reason'] = '缺自动收盘快照'
            continue

        held = inventory[close_stop]
        value, missing = _value(held, prices, key)
        p['missing'] = missing
        p['corrected_cash'] = round(states[close_stop].cash, 2)
        if value is not None:
            p['corrected_value'] = round(value, 2)
        else:
            missing_prices += 1
        try:
            row['created_at'] = _stamp(row['created_at']).replace(tzinfo=None).isoformat(' ')
            if not all(isfinite(row[k]) and row[k] >= 0 for k in ('total_assets', 'holding_val')):
                raise ValueError('原快照金额无效')
            p['original_value'] = round(row['holding_val'], 2)
            stop = _matching_prefix(row, states, balances, stamps, old_stop)
        except (ValueError, TypeError, OverflowError):
            stop = None
        if stop is None:
            unmatched += 1
            p['reason'] = '原快照余额或时间无法核实'
            continue
        old_stop = stop
        p['timing_adjusted'] = stop != bisect_right(stamps, row['created_at'])
        p['original_cash'] = round(states[stop].cash, 2)
        p['aligned'] = inventory[stop] == held
        p['original_through'] = tx[stop-1]['id'] if stop else 0
        p['corrected_through'] = tx[close_stop-1]['id'] if close_stop else 0
        if missing:
            p['reason'] = '缺收盘价 ' + '、'.join(missing)
            continue

        p['off_hours_trades'] = outside[close_stop] - outside[corrected.stop]
        p['original_pct'], p['original_pnl'] = original.append(states, stop, row['holding_val'])
        p['corrected_pct'], p['corrected_pnl'] = corrected.append(states, close_stop, value)
        paired.append(p)
        diff = value - row['holding_val']
        p['total_delta'] = round(diff, 2)
        notes = []
        if not p['aligned']:
            notes.append('股数不同，市值变化含交易影响')
        else:
            p['delta'] = p['total_delta']
            if held:
                gaps.append(abs(diff))
                prior, _ = _value(held, prices, _prior_session(day))
                if prior is not None:
                    p['prior_match'] = abs(prior - row['holding_val']) <= 1.000001
                    if p['prior_match'] and abs(diff) > 1.000001:
                        notes.append('与前一交易日估值吻合')
        if p['timing_adjusted']:
            notes.append('原记录时间有偏差，已按余额匹配流水')
        if p['off_hours_trades']:
            notes.append(f"本段含 {p['off_hours_trades']} 笔盘外成交")
        spy = _price(prices, 'SPY', key)
        if spy is None:
            missing_spy += 1
            notes.append('缺 SPY 收盘价')
        else:
            last_common = dict(date=key, position_index=corrected.index, sp500_close=spy)
            if anchor is None:
                anchor, anchor_day = spy, key
                first_common = last_common
            p['spy_pct'] = round((spy / anchor - 1) * 100, 4)
        p['reason'] = '，'.join(notes)

    last = paired[-1] if paired else {}
    off_hours = outside[close_stop]
    different = sum(not p['aligned'] for p in paired)
    missing_snapshots = len(points) - len(snapshots)
    summary = dict(total=len(snapshots), usable=len(paired), excluded_days=excluded,
                   first_day=paired[0]['day'] if paired else None, last_day=last.get('day'),
                   aligned=len(paired)-different, unaligned=different, unmatched=unmatched,
                   timing_adjusted=sum(p['timing_adjusted'] for p in points),
                   prior_matches=sum(p['prior_match'] is True for p in paired),
                   prior_eligible=sum(p['prior_match'] is not None for p in paired),
                   median_abs_gap=round(median(gaps), 2) if gaps else None,
                   missing_prices=missing_prices, missing_snapshots=missing_snapshots,
                   missing_spy=missing_spy, off_hours_trades=off_hours,
                   original_pct=last.get('original_pct'), corrected_pct=last.get('corrected_pct'),
                   original_drawdown_pct=round(original.drawdown * 100, 4) if paired else None,
                   corrected_drawdown_pct=round(corrected.drawdown * 100, 4) if paired else None,
                   original_pnl=last.get('original_pnl'), corrected_pnl=last.get('corrected_pnl'),
                   spy_first_day=anchor_day, spy_pct=last.get('spy_pct'),
                   comparison=compare_spy(first_common, last_common))
    if not paired:
        warnings.append('暂无可比较的收盘估值。')
    if excluded or missing_snapshots:
        warnings.append(f'排除 {excluded} 个非交易日或手动快照日，{missing_snapshots} 个交易日缺自动快照。')
    if unmatched or missing_prices:
        warnings.append(f'{unmatched} 个快照未能核对，{missing_prices} 日缺持仓价格。缺口不插值，两组同时跳过。')
    if different:
        warnings.append(f'{different} 日原快照与收盘股数不同，已分别按各自的截止流水计算，未计入纯估值差。')
    if off_hours:
        warnings.append(f'保留 {off_hours} 笔常规时段外的历史成交，校准时按记账时间归入首个可用收盘。')
    if missing_spy:
        warnings.append(f'{missing_spy} 日缺 SPY，基准仅在有同日价格时展示。')
    return dict(points=points, summary=summary, warnings=warnings)
