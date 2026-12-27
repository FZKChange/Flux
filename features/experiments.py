"""同源成交的前瞻对照。收盘只追加冻结的输入，页面读取时按固定规则逐笔复算。

实验与主账户共享 SQLite 读视图。实验数据独立分代，绝不写主账户或提交订单。
"""
import json
import logging
from datetime import date, timedelta
from math import isfinite

from features.account_ops import generation
from features.ai_attribution import match_ai_trades
from features.decision_windows import _stamp, close_prices
from features.experiment_exits import exit_report
from features.experiment_inputs import REASON_LABELS, snapshot_marks, validate_buy
from features.experiment_ledger import replay
from features.market_hours import is_trading_day, market_close_time
from features.position_returns import spy_price
from features.quote_rules import is_close_quote

logger = logging.getLogger(__name__)
RULES = 'forward-v1'
LABELS = dict(REASON_LABELS, unknown='无法核实 AI 成交流水', cooldown='距上次 AI 买入不足 7 天',
              no_add='已有持仓，不再加仓', concentration='买后单股超过 30%',
              reserve='买后可用现金低于 10%', cash='可用现金不足',
              valuation='其他持仓缺少同期有效报价')


def _load(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None


def _last(db, gen):
    row = db.execute('SELECT payload FROM experiment_days WHERE generation=? ORDER BY day DESC LIMIT 1',
                     (gen,)).fetchone()
    return json.loads(row[0]) if row else None


def _latest_close(now):
    d = now.date()
    if now.time() < market_close_time(d):
        d -= timedelta(days=1)
    for _ in range(10):
        if is_trading_day(d):
            return d
        d -= timedelta(days=1)
    return None


def initialize(db, now):
    """首次部署可从已核对的最近收盘开始。重启不会更换起点。"""
    db.execute('''CREATE TABLE IF NOT EXISTS experiment_days (
        generation INTEGER NOT NULL, day TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(generation, day))''')
    db.execute('''CREATE TABLE IF NOT EXISTS experiment_marks (
        generation INTEGER NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL,
        price REAL NOT NULL, quote_ts INTEGER NOT NULL, PRIMARY KEY(generation, day, symbol))''')
    gen = generation(db)
    day = _latest_close(now)
    if _last(db, gen) or not day:
        return
    row = db.execute("""SELECT total_assets,sp500_close,created_at FROM equity_snapshots
                        WHERE source='auto' AND date=?""", (day.isoformat(),)).fetchone()
    if not row or not spy_price(row[1]) or db.execute(
            'SELECT 1 FROM transactions WHERE created_at>=? LIMIT 1', (row[2],)).fetchone():
        return
    # 旧行情没有来源时间。只接受后续日期的日 K 对所有持仓和 SPY 的交叉确认。
    bars = close_prices(db, as_of=now)
    if abs(bars.get(('SPY', day.isoformat()), 0) - row[1]) > .005:
        return
    for sym, price, epoch in db.execute("""SELECT h.symbol,p.price,p.quote_ts FROM holdings h
            LEFT JOIN prices p ON h.symbol=p.symbol WHERE h.qty>0"""):
        if not spy_price(price) or (not is_close_quote(price, epoch, day) and
                                    abs(bars.get((sym, day.isoformat()), 0) - price) > .005):
            return
    _record(db, gen, day.isoformat(), row[1], None, original=row[0])


def _verified_snapshot(db, batch, txid):
    if batch is None:
        return None, None
    row = db.execute("SELECT actions_taken,market_snapshot FROM ai_trade_logs WHERE id=?",
                     (batch,)).fetchone()
    taken = _load(row[0]) if row else None
    if isinstance(taken, list):
        for action in taken:
            if isinstance(action, dict) and action.get('transaction_id') == txid:
                snap = _load(row[1])
                if isinstance(snap, dict):
                    return snap, action
    return None, None


def _events(db, last):
    rows = db.execute("""SELECT id,created_at,type,symbol,qty,price,fee,total,source,note
                         FROM transactions WHERE id>? ORDER BY id""", (last['through'],)).fetchall()
    links = {}
    if any(row[2] in ('buy', 'sell') and row[8] not in ('manual', 'limit_order') for row in rows):
        match_ai_trades(db, log_links=links)
    positions, basis = dict(last['positions']), dict(last['costs'])
    cash = last['cash']
    result = []
    for tid, ts, side, sym, qty, price, fee, total, source, note in rows:
        if side not in ('buy', 'sell', 'deposit'):
            raise ValueError('未知流水类型')
        e = dict(id=tid, ts=ts, side=side, symbol=sym, qty=qty, price=price, fee=fee or 0,
                 amount=total, ai=False, eligible=False, profitable=False)
        result.append(e)
        if side == 'deposit':
            cash += total
            continue
        if abs(total - price * qty) > .005 or qty <= 0:
            raise ValueError('成交金额异常')
        ai = source not in ('manual', 'limit_order') or (note or '').lstrip().startswith('[AI]')
        if ai:
            snap, action = _verified_snapshot(db, links.get(tid), tid)
            reason = validate_buy(snap, sym, ts) if action else 'unknown'
            frozen = action.get('frozen_at_execution') if action else None
            if type(frozen) not in (int, float) or not isfinite(frozen) or frozen < 0:
                reason, frozen = reason or 'unknown', 0.
            e.update(ai=True, eligible=reason is None, reason=reason, frozen=frozen,
                     marks=snapshot_marks(snap, ts), strict_marks=True)
        held = positions.get(sym, 0)
        if side == 'buy':
            basis[sym] = (basis.get(sym, 0.) * held + total) / (held + qty)
            positions[sym] = held + qty
            cash -= total + e['fee']
        else:
            if qty > held:
                raise ValueError('卖出数量超过主账户持仓')
            e['profitable'] = tid in links and total - e['fee'] > qty * basis[sym]
            cash += total - e['fee']
            if qty == held:
                del positions[sym], basis[sym]
            else:
                positions[sym] = held - qty
    return result, positions, cash


def _entries(db):
    shares, starts = {}, {}
    for sym, side, qty, ts, txid in db.execute("""SELECT symbol,type,qty,created_at,id FROM transactions
            WHERE type IN ('buy','sell') ORDER BY id"""):
        if side == 'buy' and shares.get(sym, 0) == 0:
            when = _stamp(ts)
            if when:
                starts[sym] = (when.date().isoformat(), txid)
        shares[sym] = shares.get(sym, 0) + (qty if side == 'buy' else -qty)
    return tuple({s: v[i] for s, v in starts.items() if shares[s] > 0} for i in range(2))


def _record(db, gen, day, spy, last, *, original=None):
    if last and (last['day'] >= day or last['rules'] != RULES):
        return
    if not last and not spy_price(spy):
        return
    cash = db.execute("""SELECT cash + (SELECT coalesce(sum(frozen_cash),0)
        FROM pending_orders WHERE status='pending') FROM account WHERE id=1""").fetchone()[0]
    holdings = list(db.execute("""SELECT h.symbol,h.qty,h.avg_cost,p.price,p.quote_ts
                       FROM holdings h LEFT JOIN prices p ON p.symbol=h.symbol WHERE h.qty>0"""))
    if last and any(not is_close_quote(p, t, date.fromisoformat(day)) for _, _, _, p, t in holdings):
        raise ValueError('收盘缺价')
    positions = {r[0]: r[1] for r in holdings}
    marks = {r[0]: r[3] for r in holdings}
    through = db.execute('SELECT coalesce(max(id),0) FROM transactions').fetchone()[0]
    entries, entry_ids = _entries(db)
    data = dict(day=day, rules=RULES, through=through, cash=cash, positions=positions,
                costs={r[0]: r[2] for r in holdings}, marks=marks, spy=spy_price(spy),
                entries=entries, entry_ids=entry_ids, events=[])
    if last:
        events, actual, expected_cash = _events(db, last)
        if positions != actual or abs(expected_cash - cash) > .005:
            raise ValueError('主账户对账差异')
        data['events'] = events
    else:
        data['last_buy'] = dict(db.execute("""SELECT symbol,max(created_at) FROM transactions
            WHERE type='buy' AND note LIKE '[AI]%' GROUP BY symbol"""))
        if original is not None:
            data['revaluation'] = round(cash + sum(q * marks[s] for s, q in positions.items()) - original, 2)
    db.execute('INSERT INTO experiment_days VALUES(?,?,?)',
               (gen, day, json.dumps(data, allow_nan=False, separators=(',', ':'))))


def on_close(db, day, spy):
    """调用方已持有主快照写事务。隔离附加记录的失败，保留主快照。"""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiment_days'").fetchone():
        return
    db.execute('SAVEPOINT forward_close')
    try:
        gen = generation(db)
        _record(db, gen, day, spy, _last(db, gen))
    except Exception as exc:
        db.execute('ROLLBACK TO forward_close')
        logger.error('[experiments] %s 对照快照未记录 %s', day, type(exc).__name__)
    finally:
        db.execute('RELEASE forward_close')


def _review(db, latest):
    result = []
    for s, entry in latest['entries'].items():
        age = (date.fromisoformat(latest['day']) - date.fromisoformat(entry)).days
        cost, mark = latest['costs'].get(s), latest['marks'].get(s)
        if age >= 30 and cost and mark and 0 < mark < cost:
            row = db.execute("SELECT note FROM transactions WHERE id=? AND symbol=? AND type='buy'",
                             (latest['entry_ids'][s], s)).fetchone()
            note = (row[0] or '').strip() if row else ''
            result.append(dict(symbol=s, days=age, pnl_pct=round((mark / cost - 1) * 100, 2),
                               unrealized=round((mark - cost) * latest['positions'][s], 2),
                               entry_reason=note[4:].strip()[:300] if note.startswith('[AI]') else None))
    return sorted(result, key=lambda x: x['pnl_pct'])


def _watch(events):
    pending = {}
    for e in events:
        if e['side'] != 'buy' or not e['ai']:
            continue
        sym = e['symbol']
        if e.get('reason') in REASON_LABELS or e.get('reason') == 'unknown':
            pending[sym] = dict(symbol=sym, ts=e['ts'], reason=LABELS[e['reason']])
        else:
            pending.pop(sym, None)
    return sorted(pending.values(), key=lambda row: row['ts'], reverse=True)[:12]


def report(db, now):
    if not db.in_transaction:
        db.execute('BEGIN')
    gen = generation(db)
    days = [json.loads(row[0]) for row in db.execute(
        'SELECT payload FROM experiment_days WHERE generation=? ORDER BY day', (gen,))]
    if not days:
        return dict(ready=False, warnings=['等待本轮账户首个持仓和 SPY 报价完整的自动收盘快照。'])
    if any(d['rules'] != RULES for d in days):
        raise ValueError('实验规则版本不一致')
    first, last = days[0], days[-1]
    events = [e for row in days for e in row['events']]
    result = replay(first, events, days[1:])
    control = result['accounts'][0]
    if control['holdings'] != last['positions'] or abs(control['cash'] - last['cash']) > .005001:
        raise ValueError('对照账户与主账本不符')
    for account in result['accounts']:
        del account['holdings']
    # 卖后跟踪价格仅用于退出观察，在回放后合并，绝不能倒灌到交易规则中。
    by_date = {d['day']: d for d in days}
    for d, sym, price in db.execute('SELECT day,symbol,price FROM experiment_marks WHERE generation=?', (gen,)):
        if d in by_date:
            by_date[d]['marks'].setdefault(sym, price)
    warnings = []
    if first.get('revaluation'):
        warnings.append(f"起点逐股收盘估值与旧快照相差 {first['revaluation']:+,.2f} 美元，已单独校准，不计入实验盈亏。")
    if any(d['spy'] is None for d in days):
        warnings.append('部分收盘缺 SPY，缺失日不比较。')
    cutoff = _latest_close(now - timedelta(hours=1))
    if cutoff:
        n = (cutoff - date.fromisoformat(first['day'])).days
        gaps = sum(1 for i in range(max(n, 0)) if is_trading_day(cutoff - timedelta(days=i))
                   and (cutoff - timedelta(days=i)).isoformat() not in by_date)
        if gaps:
            warnings.append(f'有 {gaps} 个交易日缺少完整快照，未计入观察天数。')
    pending = db.execute("SELECT count(*) FROM transactions WHERE id>? AND type IN ('buy','sell')",
                         (last['through'],)).fetchone()[0]
    return dict(result, ready=True, start_day=first['day'], as_of=last['day'],
                days=len(days)-1, target=60, reason_labels=LABELS, warnings=warnings,
                pending=pending, watch=_watch(events), review=_review(db, last),
                exits=exit_report(events, days), rules=RULES)
