"""把已匹配的 AI 成交分成买入贡献、卖出兑现、完整周期三种独立视角。

只读同一账本。买入月按建仓或加仓发生时归类，不能当作该月赚到的钱。
收益率分母为各笔含费投入之和，卖出则为所卖份额的成本。三个视角不能相加。
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, localcontext
from math import fsum, isfinite
import re
import sqlite3

from features.market_hours import CALENDAR_THROUGH, TZ_ET, is_market_open, is_trading_day
from features.trade_attribution import trade_attribution


_BJ = timezone(timedelta(hours=8))
_SIGNALS = {'trend_follow', 'mean_revert', 'stop_loss', 'take_profit', 'rebalance', 'radar_entry'}
_SOURCES = {'holding', 'watchlist', 'radar_pick'}


def _check(condition):
    if not condition:
        raise ValueError('账本无法核对')


def _tag(value, allowed):
    key = value.strip().lower() if isinstance(value, str) else ''
    return key if key in allowed else 'unknown'


def _session(et):
    if not 2024 <= et.year <= CALENDAR_THROUGH:
        return 'unknown'
    if is_market_open(et):
        return 'regular'
    return 'off_hours' if is_trading_day(et.date()) else 'closed'


def _reentry(previous, day):
    """距上次全清后经过的交易日数。同一天为零，跨节假日不计休市日。"""
    if previous is None:
        return 'first'
    _check(day >= previous)
    if previous.year < 2024 or day.year > CALENDAR_THROUGH:
        return 'unknown'
    sessions = 0
    while previous < day:
        previous += timedelta(days=1)
        sessions += int(is_trading_day(previous))
        if sessions > 5:
            return 'later'
    return 'within5'


def _result(pnl):
    return 'loss' if pnl < 0 else 'win' if pnl > 0 else 'flat'


def _rounded(value):
    _check(isfinite(value))
    return round(float(value), 6) or 0.


def _summary(key, rows, cycles=False):
    def total(name):
        return _rounded(fsum(row[name] for row in rows))

    invested = total('invested')
    pnl = total('pnl')
    wins = [row['pnl'] for row in rows if row['pnl'] > 0]
    losses = [row['pnl'] for row in rows if row['pnl'] < 0]
    n = len(rows)
    out = dict(key=key, count=n, pnl=pnl, invested=invested, realized=total('realized'),
               unrealized=total('unrealized'), fees=total('fees'),
               return_pct=round(100 * pnl / invested, 2) if invested else None,
               wins=len(wins), losses=len(losses), flat=n - len(wins) - len(losses))
    if cycles:
        avg_win = fsum(wins) / len(wins) if wins else None
        avg_loss = fsum(losses) / len(losses) if losses else None
        out.update(avg_days=round(fsum(r['days'] for r in rows) / n, 4) if n else None,
                   avg_win=_rounded(avg_win) if wins else None,
                   avg_loss=_rounded(avg_loss) if losses else None,
                   payoff_ratio=_rounded(-avg_win / avg_loss) if wins and losses else None,
                   win_rate_pct=round(100 * len(wins) / n, 2) if n else None)
    return out


def _group(rows, field, cycles=False):
    buckets = defaultdict(list)
    for row in rows:
        buckets[row[field]].append(row)
    result = [_summary(key, bucket, cycles) for key, bucket in sorted(buckets.items())]
    if field == 'symbol':
        result.sort(key=lambda r: r['pnl'])
    return result


@dataclass
class _Cycle:
    opened: datetime
    reentry: str
    qty: int = 0
    basis: Decimal = Decimal(0)
    invested: Decimal = Decimal(0)
    proceeds: Decimal = Decimal(0)
    fees: Decimal = Decimal(0)
    ai: bool = False
    unmatched: bool = False
    regular: bool = True

    def buy(self, qty, total, fee):
        # 比较成交单价和成交前剩余份额的含费平均成本，避免看未来报价。
        if not self.qty:
            entry = 'open'
        else:
            diff = (total * self.qty - self.basis * qty) / (self.qty * qty)
            entry = 'add_flat' if abs(diff) < Decimal('1e-8') else (
                'add_up' if diff > 0 else 'add_down')
        self.qty += qty
        self.basis += total + fee
        self.invested += total + fee
        return entry

    def sell(self, qty, total, fee):
        _check(self.qty >= qty > 0)
        sold_basis = self.basis * qty / self.qty
        self.proceeds += total - fee
        self.basis -= sold_basis
        self.qty -= qty
        return sold_basis

    def finish(self, symbol, stamp):
        days = (stamp - self.opened).total_seconds() / 86400
        _check(days >= 0 and not self.qty)
        pnl = _rounded(self.proceeds - self.invested)
        return dict(symbol=symbol, days=days, reentry=self.reentry, result=_result(pnl),
                    session='regular' if self.regular else 'irregular',
                    origin=('mixed' if self.unmatched else 'ai') if self.ai else 'unmatched',
                    duration='lt5' if days < 5 else 'd5_19' if days < 20 else 'd20_59' if days < 60 else 'ge60',
                    invested=_rounded(self.invested), fees=_rounded(self.fees),
                    pnl=pnl, realized=pnl, unrealized=0.)


def _calculate(db, matched):
    cols = {r[1] for r in db.execute('PRAGMA table_info(transactions)')}
    tags = ','.join(field if field in cols else 'NULL' for field in ('signal_type', 'source'))
    rows = db.execute(f"""SELECT id,type,symbol,qty,total,fee,created_at,{tags}
                          FROM transactions WHERE type IN ('buy','sell') ORDER BY id""").fetchall()
    _check(matched <= {r[0] for r in rows})
    labels = {tid: str(tid) for tid, side, *_ in rows if tid in matched and side == 'buy'}
    split = trade_attribution(db, source_by_id=labels)
    _check(split['ok'])
    lots = {r['source']: r for r in split['by_source']}
    sales = {r['id']: r['realized'] for r in split['sales']}
    opened, last_exit = {}, {}
    buys, sells, closed = [], [], []
    for tid, side, raw, qty, amount, charge, at, signal, source in rows:
        stamp = datetime.fromisoformat(at)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_BJ)
        et = stamp.astimezone(TZ_ET)
        symbol = raw if re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', raw) else 'unknown'
        session = _session(et)
        common = dict(symbol=symbol, month=et.strftime('%Y-%m'), session=session,
                      signal=_tag(signal, _SIGNALS))
        if raw not in opened:
            _check(side == 'buy')
            opened[raw] = _Cycle(stamp, _reentry(last_exit.get(raw), et.date()))
        cycle = opened[raw]
        cycle.ai |= tid in matched
        cycle.unmatched |= tid not in matched
        cycle.regular &= session == 'regular'
        total, fee = Decimal(str(amount)), Decimal(str(charge or 0))
        cycle.fees += fee
        if side == 'buy':
            entry = cycle.buy(qty, total, fee)
            if tid in matched:
                lot = lots[labels[tid]]
                _check(lot['buy_count'] == 1)
                buys.append(dict(**common, entry=entry, source=_tag(source, _SOURCES),
                                 reentry=cycle.reentry if entry == 'open' else 'add',
                                 invested=float(total + fee), pnl=lot['pnl'], fees=lot['fees'],
                                 realized=lot['realized'], unrealized=lot['unrealized']))
        else:
            basis = cycle.sell(qty, total, fee)
            pnl = sales[tid]
            _check(abs(float(total - fee - basis) - pnl) < 1e-6)
            if tid in matched:
                sells.append(dict(**common, result=_result(pnl), invested=float(basis),
                                  fees=float(fee), pnl=pnl, realized=pnl, unrealized=0.))
            if not cycle.qty:
                closed.append(cycle.finish(symbol, stamp))
                last_exit[raw] = et.date()
                del opened[raw]

    def aggregate(items, fields):
        return dict(total=_summary('all', items),
                    **{'by_' + field: _group(items, field) for field in fields})

    bought = aggregate(buys, ('symbol', 'month', 'signal', 'source', 'entry', 'session', 'reentry'))
    sold = aggregate(sells, ('symbol', 'month', 'signal', 'result', 'session'))
    # 用第二阶段的合并来源复核各买入批次，并保留其合并后才舍入的总额。
    combined = trade_attribution(db, source_by_id={i: 'ai' for i in labels})
    _check(combined['ok'])
    if labels:
        ai = next(r for r in combined['by_source'] if r['source'] == 'ai')
        summary = bought['total']
        for field in ('realized', 'unrealized', 'fees', 'pnl'):
            _check(abs(summary[field] - ai[field]) <= (len(labels) + 1) * 1e-6)
            summary[field] = ai[field]
        if summary['invested']:
            summary['return_pct'] = round(100 * summary['pnl'] / summary['invested'], 2)
    pure = [c for c in closed if c['origin'] == 'ai']
    cycles = dict(total=_summary('all', closed, True), by_origin=_group(closed, 'origin', True))
    for attr in ('duration', 'reentry', 'symbol', 'result', 'session'):
        cycles['ai_by_' + attr] = _group(pure, attr, True)
    _check(cycles['total']['count'] == combined['closed']['count'])
    return dict(ok=True, buys=bought, sells=sold, cycles=cycles)


def decision_pnl(db, matched):
    """纯 AI 周期要求每笔买卖均匹配。未匹配的交易不推断具体下单人。"""
    try:
        if not db.in_transaction:
            db.execute('BEGIN')
        with localcontext() as ctx:
            ctx.prec = 40
            return _calculate(db, set(matched))
    except (sqlite3.Error, DecimalException, TypeError, ValueError, OverflowError,
            KeyError, StopIteration, ZeroDivisionError):
        return dict(ok=False, error='AI 成交与持仓账本无法核对，暂不展示归因。')
