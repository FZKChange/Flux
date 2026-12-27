"""AI 复盘，固定历史决策的只读对照。不调用行情、模型或交易执行入口。"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from math import isfinite

from database import INITIAL_CASH
from features.ai_attribution import match_ai_trades
from features.decision_pnl import decision_pnl
from features.decision_windows import close_prices, decision_windows, _summary
from features.market_hours import TZ_ET, is_market_open, is_trading_day, now_et
from features.trade_attribution import trade_attribution
from features.trade_fees import calc_fees


_BJ = timezone(timedelta(hours=8))


def _et(raw):
    ts = datetime.fromisoformat(raw)
    return (ts if ts.tzinfo else ts.replace(tzinfo=_BJ)).astimezone(TZ_ET)


def _valid(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def _evidence(snapshot, row):
    """只用成交关联的决策前快照。报价存在不等于已证明当时行情新鲜。"""
    try:
        stamp = _et(snapshot['timestamp_beijing'])
        if not timedelta(0) <= row['et'] - stamp <= timedelta(minutes=15):
            return 'unknown', None
        sym = row['symbol']
        prices = snapshot['prices']
        if not isinstance(prices, dict):
            return 'unknown', None
        quote = (prices.get(sym) or {}).get('current')
        if not _valid(quote):
            return 'no_quote', None
        items = snapshot['holdings'] + snapshot['watchlist']
        stock = next((e for e in items if e.get('symbol') == sym), {})
        tech = stock.get('indicators') or {}
        bars = tech.get('recent_5d') or []
        if not bars or not _valid(tech.get('ma5')) or not _valid(tech.get('ma20')):
            return 'quote_only', None
        if bars[-1].get('date') != stamp.date().isoformat():
            return 'other_day', None
        trend = (quote > tech['ma5'] and tech.get('ma5_trend') == 'up')
        return 'same_day', trend
    except (AttributeError, TypeError, KeyError, IndexError, ValueError, OverflowError):
        return 'unknown', None


def _trades(db, links):
    snapshots = {}
    wanted = set(links.values())
    if wanted:
        for log_id, blob in db.execute('SELECT rowid, market_snapshot FROM ai_trade_logs WHERE market_snapshot IS NOT NULL'):
            if log_id in wanted:
                try:
                    snapshots[log_id] = json.loads(blob)
                except (ValueError, TypeError, RecursionError):
                    pass
    rows = []
    shares, costs, exits = Counter(), Counter(), {}
    for record in db.execute('SELECT id,type,symbol,qty,total,price,fee,created_at,source,signal_type '
                             'FROM transactions ORDER BY id'):
        r = dict(record)
        r['fee'] = r['fee'] or 0.
        r['et'] = _et(r['created_at'])
        r['day'] = r['et'].date()
        r['ai'] = r['id'] in links
        rows.append(r)
        if r['type'] == 'deposit':
            continue
        sym, qty = r['symbol'], r['qty']
        before = r['before'] = shares[sym]
        if not _valid(r['price']) or abs(qty*r['price'] - r['total']) > .00501:
            raise ValueError('交易价与总额不符')
        if r['type'] == 'buy':
            r['add'] = before > 0
            r['underwater'] = before > 0 and r['price'] < costs[sym]/before - 1e-8
            r['radar'] = r['source'] == 'radar_pick' or r['signal_type'] == 'radar_entry'
            r['returning'] = not before and sym in exits and timedelta(0) <= r['et']-exits[sym] < timedelta(days=10)
            if r['ai']:
                r['evidence'], r['trend'] = _evidence(snapshots.get(links[r['id']]), r)
            shares[sym] += qty
            costs[sym] += r['total'] + r['fee']
        else:
            if qty > before:
                raise ValueError('份额异常')
            shares[sym] -= qty
            costs[sym] *= shares[sym]/before
            if not shares[sym]:
                exits[sym] = r['et']
    return rows


def _input_groups(db, rows, closes, when):
    ids = {r['id']:str(r['id']) for r in rows if r['type']=='buy' and r['ai']}
    ledger = trade_attribution(db, source_by_id=ids)
    if not ledger['ok']:
        raise ValueError('归因核对失败')
    lots = {int(x['source']):x for x in ledger['by_source'] if x['source']!='unknown'}
    realized = {x['id']:x['realized'] for x in ledger['sales']}
    events = defaultdict(list)
    for r in rows:
        if not r['ai'] or not is_market_open(r['et']):
            continue
        if r['type']=='sell':
            net = realized[r['id']]
            tag = 'sold_gain' if net>0 else 'sold_loss' if net<0 else 'sold_flat'
        else:
            tag = 'add' if r['add'] else 'open'
        events[tag].append((r['et'],r['symbol'],r['price'],r['total']))
    def group(field):
        buckets = defaultdict(list)
        for r in rows:
            if r['id'] in ids:
                key = field(r)
                if key is not None:
                    buckets[key].append(r)
        out = []
        for name, buys in sorted(buckets.items()):
            profit = sum(lots[r['id']]['pnl'] for r in buys)
            amount = sum(r['total']+r['fee'] for r in buys)
            out.append(dict(key=name, count=len(buys), symbols=len(set(r['symbol'] for r in buys)),
                            invested=round(amount,2), pnl=round(profit,2), return_pct=round(100*profit/amount,2),
                            radar=sum(r['radar'] for r in buys),
                            realized=round(sum(lots[r['id']]['realized'] for r in buys),2)))
        return out
    return dict(quote=group(lambda r:r['evidence']),
                events=[dict(group=k,**_summary(v,10,{},closes,when)) for k,v in sorted(events.items())],
                overlap=group(lambda r:'both' if r['add'] and r['evidence']=='no_quote' else
                              'add_only' if r['add'] else 'missing_only' if r['evidence']=='no_quote' else 'other'),
                trend_add=group(_trend_group))


def _trend_group(r):
    if r['signal_type'] != 'trend_follow' or not r['add']:
        return None
    return 'unknown' if r['trend'] is None else ('yes' if r['trend'] else 'no')


def _skip(mode, r, last):
    if mode in ('weekly_quote','open_quote'):
        return r['evidence']=='no_quote' or _skip('weekly' if mode=='weekly_quote' else 'no_add', r, last)
    if mode == 'no_add':
        return r['add']
    if mode == 'no_loss_add':
        return r['underwater']
    if mode == 'no_radar':
        return r['radar']
    if mode == 'need_quote':
        return r['evidence']=='no_quote'
    if mode == 'no_quick_return':
        return r['returning']
    if mode == 'regular':
        return not is_market_open(r['et'])
    if mode == 'weekly':
        return r['symbol'] in last and r['et'] - last[r['symbol']] < timedelta(days=7)
    if mode == 'trend_filter':
        return _trend_group(r)=='no'
    return False


def _replay(rows, marks, mode, start=None):
    """只过滤指定 AI 买入。保持后续交易指令，以原减仓比例四舍五入到整股。"""
    cash, fees, gross = INITIAL_CASH, 0., 0.
    shares, flow, last = Counter(), Counter(), {}
    trades = skipped = limited = 0
    for r in rows:
        side, sym = r['type'], r['symbol']
        if side=='deposit':
            cash += r['total']
            continue
        original = r['qty']
        if side=='buy':
            if r['ai'] and (not start or r['day']>=start) and _skip(mode,r,last):
                skipped += 1
                continue
            qty = original
            if r['total'] + r['fee'] > cash + .00001:
                qty = max(0, int((cash+.00001)/((r['total']+r['fee'])/original)))
                limited += 1
            if not qty:
                continue
            shares[sym] += qty
            if r['ai']:
                last[sym] = r['et']
        else:
            before = r['before']
            qty = min(shares[sym],(2*shares[sym]*original + before)//(2*before))
            if not qty:
                continue
            shares[sym] -= qty
        total = r['total'] * qty / original
        fee = r['fee'] if qty==original else calc_fees(side,qty,r['price'])['total_fee']
        delta = (total if side=='sell' else -total) - fee
        flow[sym] += delta
        cash += delta
        fees += fee
        gross += total
        trades += 1
        if cash < -.01:
            raise ValueError('现金不足')
    for sym, qty in shares.items():
        if qty:
            if not _valid(marks.get(sym)):
                raise ValueError('没有对应估值')
            flow[sym] += qty*marks[sym]
    return dict(pnl=round(sum(flow.values()),2), trades=trades, fees=round(fees,2), volume=round(gross,2),
                skipped=skipped, limited=limited, flow=flow, shares=shares)


def experiments(rows, marks, *, closes=None, end=None):
    """保持实际成交价格。各对照相互独立，不视为模型重跑或可实现收益。"""
    base = _replay(rows, marks, 'actual')
    modes = ['actual','no_add','no_loss_add','weekly','no_quick_return','no_radar','need_quote',
             'regular','trend_filter','weekly_quote','open_quote']
    days = [r['day'] for r in rows if r['type']!='deposit']
    midpoint = days[0]+(days[-1]-days[0])//2 if days else None
    results = []
    for mode in modes:
        alt = _replay(rows, marks, mode)
        later = _replay(rows, marks, mode, midpoint)
        by_name = {s:alt['flow'][s]-v for s,v in base['flow'].items()}
        delta = sum(by_name.values())
        profits = sorted(by_name.values())
        adjusted = None
        if closes and end:
            diff = (alt['shares'] - base['shares']) | (base['shares'] - alt['shares'])
            if all((s,end) in closes for s in diff):
                adjusted = round(delta + sum((alt['shares'][s]-base['shares'][s])*
                                              (closes[s,end]-marks[s]) for s in diff),2)
        scaled = base['pnl']*alt['volume']/base['volume'] if base['volume'] else 0
        results.append(dict(key=mode,**{k:alt[k] for k in ('trades','skipped','limited','fees','pnl','volume')},
                            vs_scaled=round(alt['pnl']-scaled,2),
                            delta=round(delta,2), later_delta=round(later['pnl']-base['pnl'],2),
                            close_delta=adjusted,
                            minus_best=round(delta-max([0.,*profits]),2),
                            minus_worst=round(delta-min([0.,*profits]),2),
                            improve=sum(v>.005 for v in profits), hurt=sum(v<-.005 for v in profits)))
    return dict(rows=results,later_start=midpoint.isoformat() if midpoint else None,close_date=end)


def hold_months(rows, closes, cutoff):
    """每月独立重置到实际月初持仓，不把缺价当零。仅影响差额的股票需要价格。"""
    months = defaultdict(list)
    times = sorted(day for sym, day in closes if sym=='SPY' and day <= cutoff.isoformat())
    for r in rows:
        if r['type']=='deposit' or r['day']>cutoff:
            continue
        months[r['day'].isoformat()[:7]].append(r)
    out=[]
    for month, batch in sorted(months.items()):
        first = date.fromisoformat(month+'-01')
        next_month = (first+timedelta(days=32)).replace(day=1)
        last = next_month-timedelta(days=1)
        while last>=first and not is_trading_day(last):
            last -= timedelta(days=1)
        end = (last.isoformat() if next_month<=cutoff else
               max((t for t in times if t.startswith(month)),default=None))
        qty, cash, trades, ai = Counter(), 0., 0, 0
        for r in batch:
            if not end or r['day'].isoformat() > end:
                continue
            sign = 1 if r['type']=='buy' else -1
            cash -= sign*r['total'] + r['fee']
            qty[r['symbol']] += sign*r['qty']
            trades += 1
            ai += int(r['ai'])
        missing = sum(1 for k,v in qty.items() if v and (k,end) not in closes)
        delta = None
        if not missing and end and trades:
            delta=round(cash + sum(v*closes[k,end] for k,v in qty.items() if v),2)
        out.append(dict(month=month, end=end, trades=trades, ai=ai, missing=missing,
                        partial=next_month>cutoff, delta=delta, after_end=len(batch)-trades))
    return out


def monthly_contributors(rows, periods, closes):
    """两端统一用后续快照中保存的 K 线。已卖光的股票只需要期初价。"""
    positions = Counter()
    result=[]
    for month in periods:
        key, end = month['month'], month['end']
        prior = date.fromisoformat(key+'-01') - timedelta(days=1)
        for _ in range(10):
            if is_trading_day(prior):
                break
            prior -= timedelta(days=1)
        old = positions.copy()
        cash = Counter()
        for r in rows:
            day = r['day'].isoformat()
            if r['type']=='deposit' or not day.startswith(key):
                continue
            sign = 1 if r['type']=='buy' else -1
            sym = r['symbol']
            positions[sym] += sign*r['qty']
            cash[sym] -= sign*r['total'] + r['fee']
        missing, values = 0, []
        for symbol in sorted(positions):
            before = closes.get((symbol, prior.isoformat()))
            after = closes.get((symbol, end))
            if (old[symbol] and not before) or (positions[symbol] and not after):
                missing += 1
                continue
            pnl = cash[symbol] + positions[symbol]*(after or 0) - old[symbol]*(before or 0)
            if abs(pnl) >= .005:
                values.append(dict(symbol=symbol, pnl=round(pnl,2)))
        ok = bool(end and not month['after_end'] and not missing)
        result.append(dict(month=key, end=end, missing=missing,
                           items=sorted(values,key=lambda x:x['pnl']) if ok else None))
    return result


def decision_report(db, *, at=None):
    if not db.in_transaction:
        db.execute('BEGIN')
    when = at or now_et()
    links = {}
    summary, matched = match_ai_trades(db, log_links=links)
    details = decision_pnl(db, matched)
    if not details['ok']:
        return details
    try:
        rows = _trades(db, links)
        windows = decision_windows(db, matched, as_of=when)
        closes = close_prices(db, as_of=when)
        marks = {s: price or cost for s,price,cost in db.execute(
            'SELECT h.symbol,p.price,h.avg_cost FROM holdings h LEFT JOIN prices p ON p.symbol=h.symbol WHERE h.qty>0')}
        end = windows['last_date']
        if end and any(r['day'].isoformat() > end and r['type']!='deposit' for r in rows):
            end = None
        simulated = experiments(rows, marks, closes=closes, end=end)
        ledger = trade_attribution(db)
        if not ledger['ok'] or abs(ledger['pnl'] - simulated['rows'][0]['pnl']) > .00501:
            raise ValueError('基线与持仓不符')
        months = hold_months(rows,closes,when.date())
        return dict(ok=True, coverage=summary, breakdown=details, windows=windows,
                    inputs=_input_groups(db,rows,closes,when), simulations=simulated,
                    months=months, monthly_stocks=monthly_contributors(rows,months,closes),
                    as_of=when.date().isoformat())
    except (ArithmeticError, TypeError, KeyError, ValueError):
        return dict(ok=False,error='复盘数据不完整或基线未能对账，已暂停显示。')
