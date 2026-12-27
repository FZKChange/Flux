"""当前账本的累计净盈亏、清仓周期和买入来源贡献。只读，不读取备注或模型内容。"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, DecimalException, localcontext
from math import isfinite
from sqlite3 import Error as DatabaseError


ZERO = Decimal(0)


def _require(condition):
    if not condition:
        raise ValueError('账本无法核对')


def _number(value):
    _require(isinstance(value, (int, float)) and isfinite(value))
    return Decimal(str(value))


def _money(amount):
    # 保留六位供合并复算。到账本汇总的最后一步才舍入。
    value = float(round(amount, 6))
    _require(isfinite(value))
    return value or 0.


@dataclass
class _Contribution:
    realized: Decimal = ZERO
    unrealized: Decimal = ZERO
    fees: Decimal = ZERO
    buy_count: int = 0

    def add(self, other):
        self.realized += other.realized
        self.unrealized += other.unrealized
        self.fees += other.fees
        self.buy_count += other.buy_count

    def amounts(self):
        return dict(pnl=_money(self.realized + self.unrealized),
                    realized=_money(self.realized), unrealized=_money(self.unrealized),
                    fees=_money(self.fees))


@dataclass
class _Lot(_Contribution):
    shares: Decimal = ZERO
    cost: Decimal = ZERO


@dataclass
class _Position:
    qty: int = 0
    opened: datetime | None = None
    cycle_pnl: Decimal = ZERO
    net_cash: Decimal = ZERO
    lots: dict = field(default_factory=lambda: defaultdict(_Lot))

    def buy(self, qty, total, fee, stamp, source):
        if not self.qty:
            self.opened = stamp
            self.cycle_pnl = ZERO
        lot = self.lots[source]
        lot.buy_count += 1
        lot.shares += qty
        lot.cost += total + fee
        lot.fees += fee
        self.qty += qty
        self.net_cash -= total + fee

    def sell(self, qty, total, fee, stamp, cycles):
        _require(qty <= self.qty and self.opened <= stamp)
        fraction = Decimal(qty) / self.qty
        realized = ZERO
        # 每个买入来源按相同股数比例减仓。各来源保留自己的成本，
        # 合计等于该标的以移动加权平均成本计算的已实现盈亏。
        for lot in self.lots.values():
            if not lot.shares:
                continue
            weight = lot.shares / self.qty
            cost = lot.cost * fraction
            profit = (total - fee) * weight - cost
            realized += profit
            lot.realized += profit
            lot.fees += fee * weight
            lot.cost -= cost
            lot.shares -= lot.shares * fraction
        self.qty -= qty
        self.net_cash += total - fee
        self.cycle_pnl += realized
        if not self.qty:
            days = (stamp - self.opened).total_seconds() / 86400
            cycles.append((round(self.cycle_pnl, 6), days))
        return realized


def _closed_stats(cycles):
    # 只统计从建仓到全部清空的完整周期。平局参与胜率分母。
    count = len(cycles)
    wins = [p for p, _ in cycles if p > 0]
    losses = [p for p, _ in cycles if p < 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    return dict(count=count, wins=len(wins), losses=len(losses),
                flat=count - len(wins) - len(losses),
                win_rate_pct=round(100 * len(wins) / count, 2) if count else None,
                avg_days=round(sum(days for _, days in cycles) / count, 4) if count else None,
                avg_win=_money(avg_win) if wins else None,
                avg_loss=_money(avg_loss) if losses else None,
                payoff_ratio=_money(avg_win / -avg_loss) if wins and losses else None)


def _calculate(db, expected_pnl, source_by_id):
    positions = defaultdict(_Position)
    cycles, sales = [], []
    tx = db.execute('SELECT id,type,symbol,qty,total,fee,created_at FROM transactions ORDER BY id')
    for tx_id, side, symbol, qty, total, fee, at in tx:
        if side == 'deposit':
            continue
        _require(side in ('buy', 'sell') and isinstance(symbol, str) and symbol.strip())
        _require(isinstance(qty, int) and qty > 0)
        total, fee = _number(total), _number(0 if fee is None else fee)
        _require(total > 0 and fee >= 0)
        stamp = datetime.fromisoformat(at)
        position = positions[symbol]
        if side == 'buy':
            source = source_by_id.get(tx_id) or 'unknown'
            _require(isinstance(source, str))
            position.buy(qty, total, fee, stamp, source)
        else:
            realized = position.sell(qty, total, fee, stamp, cycles)
            sales.append(dict(id=tx_id, symbol=symbol, realized=_money(realized)))

    # 与首页相同，缺价或零价用账面平均成本估值，明确标记降级。
    marks = {}
    for symbol, qty, avg_cost, price in db.execute("""
        SELECT h.symbol,h.qty,h.avg_cost,p.price
        FROM holdings h LEFT JOIN prices p ON h.symbol=p.symbol WHERE h.qty<>0
    """):
        _require(symbol in positions and symbol not in marks and positions[symbol].qty == qty > 0)
        fallback = price is None or price == 0
        mark = _number(avg_cost if fallback else price)
        _require(mark > 0)
        marks[symbol] = mark, fallback

    summary = _Contribution()
    sources = defaultdict(_Contribution)
    symbols = []
    for symbol, position in positions.items():
        _require(not position.qty or symbol in marks)
        price, fallback = marks.get(symbol, (ZERO, False))
        contribution = _Contribution()
        for source, lot in position.lots.items():
            lot.unrealized = lot.shares * price - lot.cost
            contribution.add(lot)
            sources[source].add(lot)
        # 独立用累计净现金流 + 当前市值校验逐笔成本分摊。
        pnl = position.net_cash + position.qty * price
        _require(abs(pnl - contribution.realized - contribution.unrealized) < Decimal('0.000001'))
        symbols.append(dict(symbol=symbol, qty=position.qty, cost_fallback=fallback,
                            **contribution.amounts()))
        summary.add(contribution)
    symbols.sort(key=lambda row: (-row['pnl'], row['symbol']))
    if expected_pnl is not None:
        _require(abs(summary.realized + summary.unrealized - _number(expected_pnl)) <= Decimal('.01'))
    return dict(ok=True, error=None, **summary.amounts(), symbols=symbols, sales=sales,
                closed=_closed_stats(cycles), trade_count=summary.buy_count + len(sales),
                cost_fallback_count=sum(row['cost_fallback'] for row in symbols),
                by_source=[dict(source=k, buy_count=v.buy_count, **v.amounts())
                           for k, v in sorted(sources.items())])


def trade_attribution(db, *, expected_pnl=None, source_by_id=None):
    """读取同一 SQLite 视图。source_by_id 仅标明已核实的买入来源，缺省为 unknown。

    sales 按卖出流水另列已实现盈亏，不能与按买入来源归因的数字相加。
    调用方可传入同一读事务中的首页净盈亏复核。核对失败不返回部分统计。
    """
    try:
        if not db.in_transaction:
            db.execute('BEGIN')
        with localcontext() as ctx:
            ctx.prec = 40
            return _calculate(db, expected_pnl, source_by_id or {})
    except (DatabaseError, DecimalException, OverflowError, TypeError, ValueError):
        return dict(ok=False, error='持仓、流水或估值未能核对，暂不展示交易归因。')
