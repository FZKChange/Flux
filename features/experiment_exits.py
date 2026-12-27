"""逐笔观察盈利卖出的分批退出情景。各笔资金会重叠，不并入任何账户收益。"""
from math import floor, fsum

from features.decision_windows import _DAYS, _price, _stamp, _targets
from features.market_hours import is_market_open
from features.trade_fees import calc_fees


def _net_sale(qty, price):
    return qty * price - calc_fees('sell', qty, price)['total_fee']


def _spy_gain(cash, start, end):
    """用原方案多释放的现金在卖出日收盘买整股，剩余现金闲置。"""
    if not (_price(start) and _price(end)):
        return None
    qty = floor(cash / start)
    if qty < 1:
        return None
    return _net_sale(qty, end) - qty * start - calc_fees('buy', qty, start)['total_fee']


def _candidates(events, closes):
    for event in events:
        if not (event['side'] == 'sell' and event['ai'] and event.get('profitable') is True
                and event['qty'] >= 2):
            continue
        at = _stamp(event['ts'])
        if not at or not is_market_open(at):
            continue
        qty, price = event['qty'], event['price']
        delayed = qty // 2
        # 原单沿用账本实扣费，拆单后按每次实际卖出数量和价格重新计算。
        cash = qty * price - event['fee'] - _net_sale(qty - delayed, price)
        spy = closes.get(at.date().isoformat(), {}).get('spy')
        yield event['symbol'], delayed, cash, spy, _targets(at.date())


def exit_report(events, closes):
    """原卖出量一半向下取整，延至第 N 个美东交易日收盘卖出。缺价不顺延。"""
    by_day = {row['day']: row for row in closes}
    latest = max(by_day, default='')
    candidates = list(_candidates(events, by_day))
    report = []
    for days in _DAYS:
        pending = missing = 0
        changes, paired = [], []
        for symbol, qty, cash, start_spy, targets in candidates:
            target = targets.get(days)
            if target is None or target.isoformat() > latest:
                pending += 1
                continue
            row = by_day.get(target.isoformat(), {})
            price = row.get('marks', {}).get(symbol)
            if not _price(price):
                missing += 1
                continue
            delta = _net_sale(qty, price) - cash
            changes.append(delta)
            gain = _spy_gain(cash, start_spy, row.get('spy'))
            if gain is not None:
                paired.append(delta - gain)
        report.append(dict(days=days, n=len(changes), pending=pending, missing=missing,
                           delta=round(fsum(changes), 2) if changes else None,
                           vs_spy=round(fsum(paired), 2) if paired else None, spy_n=len(paired)))
    return report
