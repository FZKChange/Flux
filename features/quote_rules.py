"""模拟成交和收盘估值共用的行情时间检查。时间取行情源的 UTC 秒。"""
import math
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from features.market_hours import is_market_open, is_trading_day, market_close_time

ET = ZoneInfo('America/New_York')
MAX_TRADE_AGE = timedelta(minutes=15)
_refresh_close = None
_calls = deque()
_lock = threading.Lock()


def limit_finnhub():
    """每进程共享一个滚动分钟预算。网络调用与等待都在数据库写事务之外。"""
    while True:
        with _lock:
            now = time.monotonic()
            while _calls and now - _calls[0] >= 60:
                _calls.popleft()
            if len(_calls) < 55:
                _calls.append(now)
                return
            wait = 60 - (now - _calls[0])
        time.sleep(max(.02, wait))


def optional_price(value):
    if type(value) in (int, float) and 0 < value < 1e12 and math.isfinite(value):
        return float(value)
    return None


def quote_time(price, epoch):
    if isinstance(price, bool) or isinstance(epoch, bool):
        return None
    try:
        if not math.isfinite(float(price)) or float(price) <= 0 or int(epoch) <= 0:
            return None
        return datetime.fromtimestamp(int(epoch), ET)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def is_fresh_quote(price, epoch, at=None):
    now = at.astimezone(ET) if at else datetime.now(ET)
    tick = quote_time(price, epoch)
    return bool(tick and tick.date() == now.date() and is_market_open(now)
                and is_market_open(tick) and timedelta(0) <= now - tick <= MAX_TRADE_AGE)


def is_close_quote(price, epoch, trade_day):
    tick = quote_time(price, epoch)
    if not tick or tick.date() != trade_day or not is_trading_day(trade_day):
        return False
    close = datetime.combine(trade_day, market_close_time(trade_day), tzinfo=ET)
    return close - timedelta(minutes=5) <= tick <= close + timedelta(minutes=2)


def register_close_refresh(callback):
    global _refresh_close
    _refresh_close = callback


def refresh_for_close():
    if _refresh_close is not None:
        _refresh_close()


def store_quote(db, symbol, price, epoch, *, quote=None):
    """AI 已有实时价格时复用该报价。由记账方提交事务。"""
    at = quote_time(price, epoch)
    if at is None:
        return False
    result = db.execute("""
        INSERT INTO prices(symbol,price,quote_ts,updated_at,company_name)
        VALUES(?,?,?,datetime('now','localtime'),?)
        ON CONFLICT(symbol) DO UPDATE SET
            price=excluded.price, quote_ts=excluded.quote_ts, updated_at=excluded.updated_at
        WHERE prices.quote_ts IS NULL OR prices.quote_ts<=excluded.quote_ts
    """, (symbol, float(price), int(epoch), symbol))
    if not result.rowcount:
        return False
    # 仅在更新成功后写入本次行情附属值。旧表可能仍缺昨收和量价列。
    cols = {row[1] for row in db.execute("PRAGMA table_info(prices)")}
    if {'prev_close','day_high','day_low','volume'} <= cols:
        q = quote or {}
        volume = q.get('v', q.get('volume'))
        db.execute("""UPDATE prices SET prev_close=?, day_high=?, day_low=?, volume=?
                      WHERE symbol=? AND quote_ts=?""",
                   (optional_price(q.get('pc', q.get('prev_close'))),
                    optional_price(q.get('h', q.get('high'))),
                    optional_price(q.get('l', q.get('low'))),
                    volume if type(volume) is int and 0 <= volume < 2**63 else None,
                    symbol, int(epoch)))
    return True
