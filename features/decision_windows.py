"""成交后标的价格变动，仅在原始交易当日之后的指定交易日取价。

一笔成交一票。卖出后上涨仍记正值。主结果按成交价至目标日收盘，
超额单独按同区间双方收盘价比较。旧盘中行情缺少源时间，作为敏感性对照。
"""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import json
from math import fsum, isfinite
from statistics import median

from features.market_hours import CALENDAR_THROUGH, is_market_open, is_trading_day, market_close_time
from features.quote_rules import ET, is_fresh_quote, quote_time

_BJ = timezone(timedelta(hours=8))
_DAYS = (5, 10, 20)


def _stamp(value):
    """旧流水、任务与快照均保存北京时间，交易日以美东日期为准。"""
    if not isinstance(value, str) or len(value) < 19:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_BJ)
        return stamp.astimezone(ET)
    except (ValueError, OverflowError):
        return None


def _price(x):
    return type(x) in (int, float) and 1e-50 < x < 1e50 and isfinite(x)


@lru_cache(maxsize=512)
def _targets(day):
    # 不把缺快照的交易日跳过去，也不越过已核实的交易日历。
    result = {}
    sessions = 0
    while sessions < max(_DAYS):
        day += timedelta(days=1)
        if day.year > CALENDAR_THROUGH:
            break
        if is_trading_day(day):
            sessions += 1
            if sessions in _DAYS:
                result[sessions] = day
    return result


def _source_rows(snapshot):
    # prices 是抓取的行情字典。holdings.current_price 可能是缓存价或平均成本。
    # 缺整个字典的老格式只接受行情自选行，或有源时间的持仓报价。
    prices = snapshot.get('prices')
    if isinstance(prices, dict):
        yield from prices.items()
        return
    for field in ('watchlist', 'holdings'):
        rows = snapshot.get(field)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if field == 'watchlist':
                yield row.get('symbol'), row
            elif 't' in row:
                yield row.get('symbol'), dict(current=row.get('current_price'), t=row['t'])


def _snapshots(db, cutoff):
    if not any(r[1] == 'market_snapshot' for r in db.execute('PRAGMA table_info(ai_trade_logs)')):
        return
    # 观察价格与当日是否下单无关，避免只留下有交易的目标日。
    for raw, in db.execute('SELECT market_snapshot FROM ai_trade_logs WHERE market_snapshot IS NOT NULL'):
        try:
            snapshot = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(snapshot, dict):
            continue
        at = _stamp(snapshot.get('timestamp_beijing'))
        if at is not None and at <= cutoff:
            yield at, snapshot


def _bars(snapshot, at):
    for name in ('holdings', 'watchlist'):
        items = snapshot.get(name)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('symbol'), str):
                continue
            sym = item['symbol'].strip().upper()
            indicators = item.get('indicators')
            if not sym or not isinstance(indicators, dict):
                continue
            bars = indicators.get('recent_5d')
            if not isinstance(bars, list):
                continue
            for bar in bars:
                if not isinstance(bar, dict) or not _price(bar.get('close')):
                    continue
                try:
                    day = date.fromisoformat(bar.get('date'))
                except (TypeError, ValueError):
                    continue
                # 日内生成的同日 K 线可能仍在变化。只信其后美东日期的存档。
                if day < at.date() and day.isoformat() == bar['date'] and is_trading_day(day):
                    yield (sym, bar['date']), bar['close']


def _quotes(snapshot, at, symbols):
    for sym, quote in _source_rows(snapshot):
        if not isinstance(sym, str) or not isinstance(quote, dict):
            continue
        sym = sym.strip().upper()
        price = quote.get('current')
        if sym not in symbols or not _price(price):
            continue
        if 't' not in quote:
            yield sym, (at, True, price)
        elif _price(quote['t']) and is_fresh_quote(price, quote['t'], at):
            yield sym, (quote_time(price, quote['t']), False, price)


def _observations(db, cutoff, symbols):
    marks = defaultdict(list)
    closes, conflicts = {}, set()
    for at, snapshot in _snapshots(db, cutoff):
        for key, price in _bars(snapshot, at):
            if key in conflicts:
                continue
            if key in closes and closes[key] != price:
                conflicts.add(key)
                del closes[key]
            else:
                closes[key] = price
        if symbols and is_market_open(at):
            ticks = dict(_quotes(snapshot, at, symbols))
            spy = ticks.get('SPY')
            for sym, (tick, legacy, price) in ticks.items():
                marks[at.date(), sym].append((tick, legacy, price, spy, at))
    return closes, marks, len(conflicts)


def _cutoff(as_of):
    if as_of is None:
        return datetime.now(ET)
    if isinstance(as_of, datetime) and as_of.utcoffset() is not None:
        return as_of.astimezone(ET)
    if type(as_of) is date:
        return datetime.combine(as_of, time.max, ET)
    raise ValueError('as_of 必须是日期或带时区的时间')


def close_prices(db, *, as_of=None):
    """返回 {(大写代码, 美东日期字符串): 存档日 K 收盘价}。同键有冲突则整组排除。"""
    return _observations(db, _cutoff(as_of), None)[0]


def _intraday(marks, start, sym, target):
    candidates = marks.get((target, sym))
    if not candidates:
        return None, False, None, None
    anchor = datetime.combine(target, start.time(), ET)
    # 按时刻接近程度选取，等距时优先有源时间、较早者，绝不按价格挑选。
    _, legacy, price, spy, _ = min(candidates, key=lambda x: (abs(x[0] - anchor), x[1], x[0]))
    # 只取成交前 15 分钟内已存档的基准，目标日使用与标的同一份快照。
    first = max((q for q in marks.get((start.date(), 'SPY'), ())
                 if q[4] <= start and timedelta(0) <= start - q[0] <= timedelta(minutes=15)),
                key=lambda q: q[0], default=None)
    return price, legacy, first[2] if first else None, spy[2] if spy else None


def _summary(trades, days, marks, closes, cutoff, *, intraday=False):
    values, peers, paired = [], [], []
    by_date = defaultdict(list)
    turnover, weighted_sum = 0., 0.
    pending = missing = unstamped = calendar_gap = 0
    for start, sym, price, amount in trades:
        target = _targets(start.date()).get(days)
        if target is None:
            calendar_gap += 1
            pending += 1
            continue
        # 主样本至少到下一美东日才可能获得确认。盘中样本也等到当日收盘再固定。
        if target > cutoff.date() or (target == cutoff.date() and
                                      (not intraday or cutoff.time() < market_close_time(target))):
            pending += 1
            continue
        if intraday:
            end, legacy, a, b = _intraday(marks, start, sym, target)
            basis = price
        else:
            end, legacy = closes.get((sym, target.isoformat())), False
            basis = closes.get((sym, start.date().isoformat()))
            a = closes.get(('SPY', start.date().isoformat()))
            b = closes.get(('SPY', target.isoformat()))
        if end is None:
            missing += 1
            continue
        change = 100 * (end / price - 1)
        values.append(change)
        by_date[start.date()].append(change)
        if _price(amount):
            turnover += amount
            weighted_sum += amount*change
        unstamped += int(legacy)
        if a and b and basis:
            peers.append(100 * (b / a - 1))
            paired.append(100 * (end / basis - 1))
    n, spy_n = len(values), len(peers)
    positive = sum(v > 0 for v in values)
    return dict(days=days, eligible=len(trades), n=n, pending=pending, missing=missing,
                calendar_gap=calendar_gap, unstamped=unstamped, positive=positive,
                positive_pct=round(100 * positive / n, 2) if n else None,
                mean_pct=round(fsum(values) / n, 2) if n else None, date_count=len(by_date),
                equal_date_pct=round(fsum(fsum(v)/len(v) for v in by_date.values())/len(by_date),2) if n else None,
                weighted_pct=round(weighted_sum/turnover,2) if turnover else None,
                median_pct=round(median(values), 2) if n else None,
                spy_n=spy_n, paired_mean_pct=round(fsum(paired) / spy_n, 2) if spy_n else None,
                spy_mean_pct=round(fsum(peers) / spy_n, 2) if spy_n else None,
                excess_pp=round((fsum(paired) - fsum(peers)) / spy_n, 2) if spy_n else None)


def decision_windows(db, matched, *, as_of=None):
    """matched 为已核实 AI 的交易 ID。as_of 取指定美东日终或带时区时间。

    每个方向 total = eligible + excluded。各窗口 eligible = n + pending + missing。
    unstamped 是 n 的子集，calendar_gap 是 pending 的子集。月度以成交日分组。
    """
    cutoff = _cutoff(as_of)
    if not db.in_transaction:
        db.execute('BEGIN')
    rows = {'buy': [], 'sell': []}
    excluded = {'buy': 0, 'sell': 0}
    symbols = {'SPY'}
    groups = {'buy': defaultdict(list), 'sell': defaultdict(list)}
    cols = {r[1] for r in db.execute('PRAGMA table_info(transactions)')}
    signal = 'signal_type' if 'signal_type' in cols else 'NULL'
    amount = 'total' if 'total' in cols else 'NULL'
    for txid, side, sym, price, stamp, label, total in db.execute(
            f"SELECT id,type,symbol,price,created_at,{signal},{amount} FROM transactions WHERE type IN ('buy','sell') ORDER BY id"):
        if txid not in matched:
            continue
        at = _stamp(stamp)
        if at and at > cutoff:
            continue
        if not (at and is_market_open(at) and _price(price) and isinstance(sym, str) and sym.strip()):
            excluded[side] += 1
            continue
        sym = sym.strip().upper()
        rows[side].append((at, sym, price, total))
        group = label.strip().lower() if isinstance(label, str) else ''
        if group not in ('trend_follow','mean_revert','stop_loss','take_profit','rebalance','radar_entry'):
            group = 'other'
        groups[side][group].append(rows[side][-1])
        symbols.add(sym)
    closes, marks, conflicts = _observations(db, cutoff, symbols)
    result = dict(last_date=max((day for _, day in closes), default=None),
                  close_count=len(closes), conflicts=conflicts)
    for side, trades in rows.items():
        months = defaultdict(list)
        for trade in trades:
            months[trade[0].strftime('%Y-%m')].append(trade)
        windows = [_summary(trades, n, marks, closes, cutoff) for n in _DAYS]
        intraday = [_summary(trades, n, marks, closes, cutoff, intraday=True) for n in _DAYS]
        monthly = [dict(month=key, **_summary(batch, 10, marks, closes, cutoff))
                   for key, batch in sorted(months.items())]
        by_signal = [dict(group=key, **_summary(batch, 10, marks, closes, cutoff))
                     for key, batch in sorted(groups[side].items())]
        result[side] = dict(total=len(trades)+excluded[side], eligible=len(trades),
                            excluded=excluded[side], windows=windows, monthly=monthly,
                            groups=by_signal, intraday=intraday)
    return result
