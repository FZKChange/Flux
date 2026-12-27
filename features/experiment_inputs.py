"""B/C 只读取本次 AI 决策前保存的快照。不得用成交补价或后来缓存的日 K 补证。"""
from datetime import timedelta

from features.decision_windows import _price, _stamp
from features.market_hours import is_trading_day
from features.quote_rules import is_fresh_quote


REASON_LABELS = {
    'missing_snapshot': '缺决策快照或快照时间异常',
    'missing_quote': '决策前缺有效报价或来源时间',
    'stale_quote': '报价超时、晚于快照或不在常规交易时段',
    'quote_conflict': '模型收到的价格与来源报价不一致',
    'missing_indicators': '缺少均线、趋势或近五日日 K',
    'invalid_candles': '日 K 缺失、过期或日期异常',
}


def _window(snapshot, decision_ts):
    """成交时间为本笔使用证据的最晚时刻。triggered_at 在采集之前，不能当快照时间。"""
    if isinstance(snapshot, dict):
        captured = _stamp(snapshot.get('timestamp_beijing'))
        end = _stamp(decision_ts)
        if captured and end and captured <= end:
            return captured, end
    return None


def _quote_reason(quote, captured, end):
    if not isinstance(quote, dict):
        return 'missing_quote'
    price, epoch = quote.get('current'), quote.get('t')
    if not _price(price) or type(epoch) is not int or epoch <= 0:
        return 'missing_quote'
    if not is_fresh_quote(price, epoch, captured) or not is_fresh_quote(price, epoch, end):
        return 'stale_quote'
    return None


def snapshot_marks(snapshot, decision_ts):
    """仓位估值可以使用缺少技术指标的实时报价，不接受持仓成本或缓存价兜底。"""
    window = _window(snapshot, decision_ts)
    if not window or not isinstance(snapshot.get('prices'), dict):
        return {}
    return {sym: float(quote['current']) for sym, quote in snapshot['prices'].items()
            if isinstance(sym, str) and sym and not _quote_reason(quote, *window)}


def _valid_bars(bars, today):
    # auto_trader 返回升序的最近五根，末尾可能是尚未收盘的当日条。
    # 当日条只按盘中数据对待，不能顶替前一交易日的完整收盘记录。
    if any(not isinstance(bar, dict) or not _price(bar.get('close')) for bar in bars):
        return False
    expected = today
    for i, bar in enumerate(reversed(bars)):
        if i == 0 and bar.get('date') == today.isoformat():
            continue
        while True:
            expected -= timedelta(days=1)
            if expected.year < 2024:
                return False
            if is_trading_day(expected):
                break
        if bar.get('date') != expected.isoformat():
            return False
    return True


def validate_buy(snapshot, symbol, decision_ts):
    """返回拦截原因键，None 表示证据合格。只检查技术数据是否可用，不筛趋势方向。"""
    window = _window(snapshot, decision_ts)
    if not window:
        return 'missing_snapshot'
    prices = snapshot.get('prices')
    if not isinstance(prices, dict) or not isinstance(symbol, str) or not symbol:
        return 'missing_quote'
    quote = prices.get(symbol)
    reason = _quote_reason(quote, *window)
    if reason:
        return reason
    # 模型提示词按持仓和自选股两类拼接。prices 本身不会直接发给模型。
    matches = []
    for field, price_key in (('holdings', 'current_price'), ('watchlist', 'current')):
        items = snapshot.get(field)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get('symbol') == symbol:
                    matches.append((item.get(price_key), item.get('indicators')))
    if not matches:
        return 'missing_indicators'
    displayed, tech = matches[0]
    if len(matches) != 1 or not _price(displayed) or displayed != quote['current']:
        return 'quote_conflict'
    if (not isinstance(tech, dict) or not _price(tech.get('ma5')) or not _price(tech.get('ma20'))
            or tech.get('ma5_trend') not in ('up', 'flat', 'down')):
        return 'missing_indicators'
    bars = tech.get('recent_5d')
    if not isinstance(bars, list) or len(bars) != 5:
        return 'missing_indicators'
    if not _valid_bars(bars, window[0].date()):
        return 'invalid_candles'
    return None
