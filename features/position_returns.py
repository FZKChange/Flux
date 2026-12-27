"""股票组合表现。只读回放流水，不修改历史估值或现金。

每个估值区间用期初买入、期末卖出的约定近似时间加权收益。
中途全部清仓时可以准确确定市值为零，因而能在此处再分段。
充值只供核对现金用，不进入任何一段的收益或盈亏。
"""
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from itertools import groupby
from math import isfinite
from typing import NamedTuple
from zoneinfo import ZoneInfo


# 可选旧库迁移参数。新库没有需要回溯匹配的费用调整。
_FEE_REPAIR = ''
_REPAIRED_SELL_IDS = frozenset()
_BJ = timezone(timedelta(hours=8))
_ET = ZoneInfo('America/New_York')
_CENT = .010001


class _State(NamedTuple):
    cash: float
    legacy_delta: float
    shares: int
    purchases: float
    sales: float


def spy_price(value):
    """只接受可用于计算价格收益的有效 SPY 报价，空值不向前填充。"""
    if isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return price if isfinite(price) and price > 0 else None


def compare_spy(start, end):
    """两个共同快照间的价格涨幅与持仓净收益。超额按未舍入的差值计算。"""
    if not start or not end or start['date'] >= end['date']:
        return None
    left, right = spy_price(start.get('sp500_close')), spy_price(end.get('sp500_close'))
    if left is None or right is None or start['position_index'] <= 0:
        return None
    spy = (right / left - 1) * 100
    held = (end['position_index'] / start['position_index'] - 1) * 100
    return dict(first_date=start['date'], last_date=end['date'],
                position_return_pct=round(held, 2), price_return_pct=round(spy, 2),
                excess_pp=round(held - spy, 2))


def benchmark_summary(rows):
    """只在共同快照上比较。建仓基点和未配对的最新估值不参与对比。"""
    observed = [row for row in rows if not row.get('is_baseline') and not row.get('is_live')]
    matched = [row for row in observed if spy_price(row.get('sp500_close')) is not None]
    comparison = compare_spy(matched[0], matched[-1]) if len(matched) >= 2 else None
    return dict(symbol='SPY', observations=len(matched), missing_count=len(observed) - len(matched),
                comparison=comparison)


def _ledger(transactions, initial_cash):
    # 模拟器只允许做多。全账户股数只用来判断是否全部平仓。
    states = [_State(initial_cash, 0., 0, 0., 0.)]
    for t in transactions:
        cash, delta, shares, buys, sells = states[-1]
        total, fee = t['total'], t['fee'] or 0.
        if t['type'] == 'buy':
            cash -= total + fee
            buys += total + fee
            shares += t['qty']
        elif t['type'] == 'sell':
            cash += total - fee
            sells += total - fee
            shares -= t['qty']
            if t['created_at'] < _FEE_REPAIR and t['id'] in _REPAIRED_SELL_IDS:
                delta += fee
        elif t['type'] == 'deposit':
            cash += total
        else:
            raise ValueError('未识别的交易类型，无法计算持仓收益')
        if shares < 0 or not isfinite(cash):
            raise ValueError('交易流水无法核对')
        states.append(_State(cash, delta, shares, buys, sells))
    return states


def _matching_prefix(row, states, balances, times, previous):
    """按余额核对截止流水。仅在唯一解或时间也能确认时采用。

    旧手动快照在收盘覆盖后可能还保留盘中时间。总资产减市值包含
    挂单冻结的现金，因此下单和撤单均无需作为外部资金流处理。
    """
    stamp = row['created_at']
    observed = row['total_assets'] - row['holding_val']
    predicted = bisect_right(times, stamp)
    old = stamp < _FEE_REPAIR
    candidates = balances[old]
    lo = bisect_left(candidates, (observed - _CENT, -1))
    hi = bisect_right(candidates, (observed + _CENT, len(states)))
    matches = [i for _, i in candidates[lo:hi] if i >= previous and
               (states[i].shares > 0) == (row['holding_val'] > 0)]
    if predicted in matches:
        return predicted
    # 交易时间与记录时间有误差时只接受同一估值日前后的唯一解；
    # 禁止用很久以后的交易恰好相同的余额来推断旧快照。
    if len(matches) == 1:
        i = matches[0]
        boundary = times[i - 1] if i > predicted else times[i]
        if abs(datetime.fromisoformat(boundary) - datetime.fromisoformat(stamp)) <= timedelta(days=1):
            return i
    return None


def _advance(states, start, stop, opening, closing, index):
    """按真实清仓点分段。无持仓、无投入时保持之前的指数。"""
    def factor(left, right, before, after):
        invested = before + (right.purchases - left.purchases)
        if invested == 0:
            return 1.
        return (after + (right.sales - left.sales)) / invested

    left = start
    for i in range(start + 1, stop):
        if states[i].shares == 0 and states[i - 1].shares > 0:
            index *= factor(states[left], states[i], opening, 0.)
            left, opening = i, 0.
    return index * factor(states[left], states[stop], opening, closing)


def position_history(db, initial_cash=100_000., *, live_holding=None, live_date=None):
    """返回按美东日期排序的估值及核对计数。可追加未入库的当前估值。"""
    tx = db.execute('SELECT id, type, qty, total, fee, created_at FROM transactions ORDER BY id').fetchall()
    states = _ledger(tx, initial_cash)
    times = [t['created_at'] for t in tx]
    balances = {
        False: sorted((s.cash, i) for i, s in enumerate(states)),
        True: sorted((s.cash + s.legacy_delta, i) for i, s in enumerate(states)),
    }
    first_buy = next((t['created_at'] for t in tx if t['type'] == 'buy'), None)
    inception = (datetime.fromisoformat(first_buy).replace(tzinfo=_BJ)
                 .astimezone(_ET).date().isoformat()) if first_buy else None
    meta = dict(skipped_count=0, duplicate_count=0, fee_adjusted_count=0,
                timing_adjusted_count=0, inception=inception)
    rows = []
    previous, opening, index = 0, 0., 1.

    def append(row, stop):
        nonlocal previous, opening, index
        closing = row['holding_val']
        index = _advance(states, previous, stop, opening, closing, index)
        row['position_index'] = index
        row['position_pnl'] = closing + states[stop].sales - states[stop].purchases
        rows.append(row)
        previous, opening = stop, closing

    snapshots = db.execute('SELECT * FROM equity_snapshots ORDER BY substr(date,1,10), created_at DESC, id DESC')
    for day, group in groupby(snapshots, key=lambda s: s['date'][:10]):
        # 同日优先保留能核对的收盘记录，其次是最后一条手动记录。
        batch = list(map(dict, group))
        for row in batch:
            if len(row['date']) > 10:
                # 旧版手动快照日期含时分秒，早期迁移补列时无差别填了 auto。
                row['source'] = 'manual'
        batch.sort(key=lambda r: r.get('source') == 'manual')
        meta['duplicate_count'] += len(batch) - 1
        for row in batch:
            stop = _matching_prefix(row, states, balances, times, previous)
            if stop is None:
                continue
            row['date'] = day
            if row['created_at'] < _FEE_REPAIR and states[stop].legacy_delta:
                meta['fee_adjusted_count'] += 1
            if stop != bisect_right(times, row['created_at']):
                meta['timing_adjusted_count'] += 1
            append(row, stop)
            break
        else:
            meta['skipped_count'] += 1

    # 单纯充值或周末刷新页面不增加虚假的收益采样点。
    if live_holding is not None and inception and (
            not rows or abs(live_holding - opening) > 1e-7 or
            any(t['type'] != 'deposit' for t in tx[previous:])):
        day = live_date or datetime.now(_ET).date().isoformat()
        append(dict(date=day, holding_val=live_holding, is_live=True), len(tx))
    return rows, meta
