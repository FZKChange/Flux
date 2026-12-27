"""模拟账户共用主账户的成交序列。这里只做内存回放，不发单、不访问行情或数据库。

净值按收盘和出入金分段。出入金前用当时最后已知价格估值，不预用当日收盘价。
持仓指数另按 position_returns 的买入期初、卖出期末、清仓分段约定计算。
"""
from collections import Counter, deque
from datetime import datetime, timedelta
from math import isfinite

from features.trade_fees import calc_fees


_EPS = 1e-7


def _valid(n):
    return type(n) in (int, float) and isfinite(n) and n > 0


def _money(n):
    if type(n) not in (int, float) or not isfinite(n) or n < 0:
        raise ValueError('实验账户金额异常')
    return n


def _pct(index):
    return round(100 * (index - 1), 4)


class _Book:
    def __init__(self, name, start):
        self.name = name
        self.cash = _money(start['cash'])
        self.holdings = dict(start['positions'])
        if any(type(q) is not int or q <= 0 for q in self.holdings.values()):
            raise ValueError('起始持仓异常')
        self.last_buy = dict(start.get('last_buy', {}))
        self.blocked = Counter()
        self.trades = 0
        self.turnover = self.fees = self.flows = 0.
        self.invested = self._value(start['marks'])
        self.sales = 0.
        self.initial = self.opening = self.equity = self.cash + self.invested
        self.position_index = self.index = self.peak = 1.
        self.drawdown = self.exposure = 0.
        self.samples = 0

    def _value(self, marks):
        if any(not _valid(marks.get(s)) for s in self.holdings):
            raise ValueError('持仓估值缺价')
        return sum(q * marks[s] for s, q in self.holdings.items())

    def _segment(self, equity):
        if self.opening > 0:
            self.index *= equity / self.opening
        elif equity > 0:
            raise ValueError('期初资产异常')
        self.opening = equity

    def flow(self, amount, marks):
        if self.cash + amount < -_EPS:
            raise ValueError('实验账户提现超出余额')
        self._segment(self.cash + self._value(marks))
        self.opening += amount
        self.flows += amount
        self.cash += amount

    def _position_segment(self, value):
        if self.invested:
            self.position_index *= (value + self.sales) / self.invested
        self.invested = value
        self.sales = 0.

    def _reject(self, e, fee, marks):
        """按首个触发条件计一次。被挡下的订单不占用下一次买入间隔。"""
        sym, qty, price = e['symbol'], e['qty'], e['price']
        after = self.cash - qty * price - fee
        if not e['ai']:
            return 'cash' if after < -_EPS else None
        if e.get('eligible') is not True:
            return e.get('reason') or 'unknown'
        held = self.holdings.get(sym, 0)
        if self.name == 'B' and sym in self.last_buy:
            gap = datetime.fromisoformat(e['ts']) - datetime.fromisoformat(self.last_buy[sym])
            if gap < timedelta(days=7):
                return 'cooldown'
        if self.name == 'C' and held:
            return 'no_add'
        # 逐账户核验风险计算所需的报价。成交股取本笔价格，其他股票须有同期报价。
        if e.get('strict_marks') and any(s != sym and not _valid(e.get('marks', {}).get(s))
                                         for s in self.holdings):
            return 'valuation'
        equity = self.cash + self._value(marks) - fee
        if (held + qty) * price > .30 * equity + _EPS:
            return 'concentration'
        # 账户资产含挂单冻结额，但这部分资金不可用于满足可用现金下限。
        if after - _money(e.get('frozen', 0.)) < .10 * equity - _EPS:
            return 'reserve'
        return None

    def trade(self, e, marks, before, recent):
        sym, side, qty, price = e['symbol'], e['side'], e['qty'], e['price']
        fee = _money(e['fee'])
        held = self.holdings.get(sym, 0)
        if side == 'buy':
            if self.name != 'A':
                reason = self._reject(e, fee, marks)
                if reason:
                    self.blocked[reason] += 1
                    recent.append(dict(ts=e['ts'], symbol=sym, account=self.name, reason=reason, qty=qty))
                    return
            self.holdings[sym] = held + qty
            self.cash -= price * qty + fee
            self.invested += price * qty + fee
            if e['ai']:
                self.last_buy[sym] = e['ts']
        else:
            if qty > before:
                raise ValueError('主账户卖出数量异常')
            # 用主账户卖出前的持仓确定比例，四舍五入到整股。主账户清仓时对照也清仓。
            qty = (2 * held * qty + before) // (2 * before)
            if not qty:
                return
            if qty != e['qty']:
                fee = calc_fees(side, qty, price)['total_fee']
            self.cash += price * qty - fee
            self.sales += price * qty - fee
            if held == qty:
                del self.holdings[sym]
                if not self.holdings:
                    self._position_segment(0.)
            else:
                self.holdings[sym] -= qty
        if not isfinite(self.cash) or self.cash < -_EPS:
            raise ValueError('成交后账户余额异常')
        self.trades += 1
        self.turnover += qty * price
        self.fees += fee

    def close(self, marks):
        value = self._value(marks)
        self.equity = self.cash + value
        self._segment(self.equity)
        self._position_segment(value)
        self.peak = max(self.peak, self.index)
        self.drawdown = min(self.drawdown, self.index / self.peak - 1)
        if self.equity > 0:
            self.exposure += value / self.equity
            self.samples += 1
        return _pct(self.index)

    def summary(self):
        return dict(id=self.name, cash=round(self.cash, 2), holdings=self.holdings,
                    equity=round(self.equity, 2), pnl=round(self.equity - self.initial - self.flows, 2),
                    return_pct=_pct(self.index), position_return_pct=_pct(self.position_index),
                    drawdown_pct=round(100 * self.drawdown, 4),
                    exposure_pct=round(100 * self.exposure / self.samples, 2) if self.samples else None,
                    turnover=round(self.turnover, 2), fees=round(self.fees, 2), trades=self.trades,
                    blocked=dict(self.blocked))


def replay(baseline, events, closes):
    """输入为同一代账户的顺序流水和收盘记录。最后收盘之后的成交留待下一次。"""
    books = [_Book(name, baseline) for name in 'ABC']
    marks = dict(baseline['marks'])
    start = through = baseline['through']
    spy = baseline.get('spy')
    series = [dict(day=baseline['day'], A=0., B=0., C=0., spy=0. if _valid(spy) else None)]
    recent = deque(maxlen=12)
    stream = (e for e in events if e['id'] > start)
    event = next(stream, None)
    for close in closes:
        if close['day'] <= series[-1]['day'] or close['through'] < through:
            raise ValueError('实验快照顺序异常')
        while event and event['id'] <= close['through']:
            if event['id'] <= through:
                raise ValueError('实验流水顺序异常')
            through = event['id']
            marks.update({s: p for s, p in event.get('marks', {}).items() if _valid(p)})
            side = event['side']
            if side in ('deposit', 'withdraw'):
                amount = _money(event['amount']) * (1 if side == 'deposit' else -1)
                for book in books:
                    book.flow(amount, marks)
            elif side in ('buy', 'sell'):
                sym = event['symbol']
                if not _valid(event['price']) or type(event['qty']) is not int or event['qty'] <= 0:
                    raise ValueError('成交价格或数量异常')
                marks[sym] = event['price']
                before = books[0].holdings.get(sym, 0)
                for book in books:
                    book.trade(event, marks, before, recent)
            else:
                raise ValueError('未知实验流水')
            event = next(stream, None)
        if through != close['through']:
            raise ValueError('实验快照未找到截止流水')
        # 收盘估值必须取到本日价格。缺失时不能沿用上一日或盘中价格。
        marks = dict(close['marks'])
        point = {book.name: book.close(marks) for book in books}
        end = close.get('spy')
        point.update(day=close['day'], spy=_pct(end / spy) if _valid(spy) and _valid(end) else None)
        series.append(point)
    return dict(accounts=[b.summary() for b in books], series=series, recent=list(reversed(recent)))
