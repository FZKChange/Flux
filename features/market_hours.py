"""
features/market_hours.py — 时区 & 市场状态模块
────────────────────────────────────────────────
职责:
  - 判断当前美股市场状态（盘前 / 交易中 / 盘后 / 已收盘）
  - 提供北京时间 ↔ 美东时间转换工具
  - 暴露 GET /api/market/status 接口
  - 供其他模块（limit_orders、equity_curve）调用

美股交易时段（美东时间 ET）:
  盘前交易  04:00 – 09:30
  正式交易  09:30 – 16:00（提前收盘日 13:00 结束）
  盘后交易  16:00 – 20:00（提前收盘日为 13:00 – 17:00）
  休市      20:00 – 次日 04:00，及周六、周日

注意: 本模块使用 pytz 处理夏令时（EDT/EST 自动切换）
"""

from datetime import datetime, time, date, timedelta
import pytz
from flask import Blueprint, jsonify

market_hours_bp = Blueprint('market_hours', __name__)

# 时区定义
TZ_ET = pytz.timezone('America/New_York')   # 美东（自动处理 EDT/EST）
TZ_CN = pytz.timezone('Asia/Shanghai')       # 北京时间（CST，UTC+8）

# 美股交易时段边界（美东时间）
MARKET_PRE_OPEN  = time(4,  0)   # 盘前开始
MARKET_OPEN      = time(9, 30)   # 正式开盘
MARKET_CLOSE     = time(16, 0)   # 正式收盘
MARKET_POST_CLOSE = time(20, 0)  # 盘后结束

# 纽交所股票常规交易时段。新增年份时需同时更新整日休市和提前收盘表。
# https://www.nyse.com/trade/hours-calendars
# https://ir.theice.com/press/news-details/2026/NYSE-Group-Announces-2027-2028-and-2029-Holiday-and-Early-Closings-Calendar/default.aspx
CALENDAR_THROUGH = 2029
_MARKET_HOLIDAYS = {
    date(2024,  1,  1),  # 元旦
    date(2024,  1, 15),  # 马丁·路德·金日
    date(2024,  2, 19),  # 总统日
    date(2024,  3, 29),  # 耶稣受难日
    date(2024,  5, 27),  # 阵亡将士纪念日
    date(2024,  6, 19),  # 六月节
    date(2024,  7,  4),  # 独立日
    date(2024,  9,  2),  # 劳动节
    date(2024, 11, 28),  # 感恩节
    date(2024, 12, 25),  # 圣诞节
    date(2025,  1,  1),  # 元旦
    date(2025,  1,  9),  # 全国哀悼日
    date(2025,  1, 20),  # 马丁·路德·金日
    date(2025,  2, 17),  # 总统日
    date(2025,  4, 18),  # 耶稣受难日
    date(2025,  5, 26),  # 阵亡将士纪念日
    date(2025,  6, 19),  # 六月节
    date(2025,  7,  4),  # 独立日
    date(2025,  9,  1),  # 劳动节
    date(2025, 11, 27),  # 感恩节
    date(2025, 12, 25),  # 圣诞节
    date(2026,  1,  1),  # 元旦
    date(2026,  1, 19),  # 马丁·路德·金日
    date(2026,  2, 16),  # 总统日
    date(2026,  4,  3),  # 耶稣受难日
    date(2026,  5, 25),  # 阵亡将士纪念日
    date(2026,  6, 19),  # 六月节
    date(2026,  7,  3),  # 独立日（7/4 是周六，提前补休）
    date(2026,  9,  7),  # 劳动节
    date(2026, 11, 26),  # 感恩节
    date(2026, 12, 25),  # 圣诞节
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
    # 2028 年元旦为周六，纽交所不另行补休。
    date(2028, 1, 17), date(2028, 2, 21), date(2028, 4, 14), date(2028, 5, 29),
    date(2028, 6, 19), date(2028, 7, 4), date(2028, 9, 4), date(2028, 11, 23),
    date(2028, 12, 25),
    date(2029, 1, 1), date(2029, 1, 15), date(2029, 2, 19), date(2029, 3, 30),
    date(2029, 5, 28), date(2029, 6, 19), date(2029, 7, 4), date(2029, 9, 3),
    date(2029, 11, 22), date(2029, 12, 25),
}
_EARLY_CLOSE_DAYS = {
    date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24),
    date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
    date(2028, 7, 3), date(2028, 11, 24),
    date(2029, 7, 3), date(2029, 11, 23), date(2029, 12, 24),
}


# ─── 核心工具函数（供其他模块 import 使用）─────────────────────────────────────

def now_et() -> datetime:
    """返回当前美东时间"""
    return datetime.now(TZ_ET)


def now_cn() -> datetime:
    """返回当前北京时间"""
    return datetime.now(TZ_CN)


def et_to_cn(dt_et: datetime) -> datetime:
    """美东时间转北京时间"""
    if dt_et.tzinfo is None:
        dt_et = TZ_ET.localize(dt_et)
    return dt_et.astimezone(TZ_CN)


def cn_to_et(dt_cn: datetime) -> datetime:
    """北京时间转美东时间"""
    if dt_cn.tzinfo is None:
        dt_cn = TZ_CN.localize(dt_cn)
    return dt_cn.astimezone(TZ_ET)


def is_market_holiday(d: date) -> bool:
    """判断是否为美股假日"""
    return d in _MARKET_HOLIDAYS


def is_trading_day(d: date = None) -> bool:
    """判断美东交易日。尚未核对的年份暂停撮合，避免把假日当成普通工作日。"""
    if d is None:
        d = now_et().date()
    return 2024 <= d.year <= CALENDAR_THROUGH and d.weekday() < 5 and not is_market_holiday(d)


def market_close_time(d: date) -> time:
    """交易日的美东本地收盘时刻。是否开市由 is_trading_day 判断。"""
    return time(13) if d in _EARLY_CLOSE_DAYS else MARKET_CLOSE


def _as_et(at: datetime | None) -> datetime:
    if at is None:
        return now_et()
    if at.utcoffset() is None:
        raise ValueError('请提供带时区的交易时间')
    return at.astimezone(TZ_ET)


AI_WINDOW_HOUR, AI_WINDOW_MINUTE = 23, 30


def next_analysis_bj(now):
    """下次正常调度窗口，跳过休市日。北京没有夏令时。"""
    when = now.astimezone(TZ_CN)
    start = when.replace(hour=AI_WINDOW_HOUR, minute=AI_WINDOW_MINUTE, second=0, microsecond=0)
    for offset in range(15):
        tick = start + timedelta(days=offset)
        if tick > when and is_market_open(tick):
            return tick.strftime('%Y-%m-%d %H:%M')
    return None


def get_market_status() -> dict:
    """
    返回当前市场状态字典，供 API 和其他模块使用

    返回结构:
    {
        "status":        "open" | "pre_market" | "after_hours" | "closed",
        "status_cn":     "交易中" | "盘前交易" | "盘后交易" | "已收盘",
        "status_color":  "green" | "yellow" | "orange" | "red",
        "et_time":       "11:45 AM",
        "et_date":       "Mon, Jun 03 2025",
        "cn_time":       "23:45",
        "cn_date":       "2025-06-03",
        "is_trading_day": True,
        "next_open_cn":  "明天 21:30",   # 下次正式开盘（北京时间）
        "is_open":       True,            # 是否在正式交易时段
    }
    """
    et_now = now_et()
    cn_now = et_to_cn(et_now)
    et_time = et_now.time().replace(second=0, microsecond=0)
    et_date = et_now.date()

    trading_day = is_trading_day(et_date)

    # 判断市场状态
    if not trading_day:
        status = 'closed'
    elif et_time < MARKET_PRE_OPEN:
        status = 'closed'
    elif et_time < MARKET_OPEN:
        status = 'pre_market'
    elif et_time < market_close_time(et_date):
        status = 'open'
    elif et_time < (time(17) if et_date in _EARLY_CLOSE_DAYS else MARKET_POST_CLOSE):
        status = 'after_hours'
    else:
        status = 'closed'

    status_map = {
        'open':         ('交易中',   'green'),
        'pre_market':   ('盘前交易', 'yellow'),
        'after_hours':  ('盘后交易', 'orange'),
        'closed':       ('已收盘',   'red'),
    }
    status_cn, status_color = status_map[status]
    if et_date.year > CALENDAR_THROUGH:
        status_cn = '交易日历待更新'

    # 计算下次正式开盘时间（北京时间显示）
    next_open_cn = _next_open_cn(et_now)

    return {
        'status':         status,
        'status_cn':      status_cn,
        'status_color':   status_color,
        'is_open':        status == 'open',
        'is_trading_day': trading_day,
        'close_et':       market_close_time(et_date).strftime('%H:%M') if trading_day else None,
        'calendar_through': CALENDAR_THROUGH,
        'calendar_update_due': et_date.year >= CALENDAR_THROUGH,
        'et_time':        et_now.strftime('%I:%M %p'),
        'et_date':        et_now.strftime('%a, %b %d %Y'),
        'cn_time':        cn_now.strftime('%H:%M'),
        'cn_date':        cn_now.strftime('%Y-%m-%d'),
        'next_open_cn':   next_open_cn,
        'next_analysis_bj': next_analysis_bj(cn_now),
    }


def is_market_open(at: datetime | None = None) -> bool:
    """常规交易时段含开盘时刻、不含收盘时刻。可传任意带时区的时间。"""
    et = _as_et(at)
    return is_trading_day(et.date()) and MARKET_OPEN <= et.time() < market_close_time(et.date())


def just_closed(at: datetime | None = None) -> bool:
    """交易日收盘后的第一分钟，兼容旧调用方。"""
    et = _as_et(at)
    close = market_close_time(et.date())
    return is_trading_day(et.date()) and et.time().replace(second=0, microsecond=0) == close


def _next_open_cn(et_now: datetime) -> str:
    """计算下次正式开盘的北京时间描述，如 '今天 21:30' 或 '明天 21:30'"""
    # 找下一个交易日
    check = et_now.date()
    # 如果今天是交易日且还没开盘，就是今天
    t = et_now.time()
    if is_trading_day(check) and t < MARKET_OPEN:
        next_day = check
    else:
        # 否则找下一个交易日
        next_day = check + timedelta(days=1)
        while not is_trading_day(next_day):
            if not 2024 <= next_day.year <= CALENDAR_THROUGH:
                return '交易日历待更新'
            next_day += timedelta(days=1)

    # 构造开盘时间（美东）并转北京时间
    open_et = TZ_ET.localize(datetime.combine(next_day, MARKET_OPEN))
    open_cn = open_et.astimezone(TZ_CN)

    # 判断是"今天"还是"明天"还是具体日期（北京时间视角）
    today_cn = et_to_cn(et_now).date()
    open_cn_date = open_cn.date()
    if open_cn_date == today_cn:
        prefix = '今天'
    elif open_cn_date == today_cn + timedelta(days=1):
        prefix = '明天'
    else:
        prefix = open_cn.strftime('%m月%d日')

    return f"{prefix} {open_cn.strftime('%H:%M')}"


# ─── API 路由 ──────────────────────────────────────────────────────────────────

@market_hours_bp.route('/api/market/status')
def api_market_status():
    """
    GET /api/market/status
    返回当前市场状态、北京/美东时间、下次开盘时间
    """
    return jsonify(get_market_status())
