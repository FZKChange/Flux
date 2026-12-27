"""盘后对账。原始快照和策略实验不读取此处价格，网页只读本地数据。"""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
import logging
import math
import re
import threading
import time

import requests

from database import get_db_conn
from features import market_bars
from features.account_ops import generation
from features.market_hours import is_market_open, is_trading_day, now_et
from features.quality_valuation import build_valuation, required_by_day
from features.quote_rules import ET, is_close_quote, is_fresh_quote, quote_time

logger = logging.getLogger(__name__)


def initialize(db):
    # 单条 DDL 不隐式提交调用方的事务。不同账户代次各自保留来源。
    db.execute("""CREATE TABLE IF NOT EXISTS quality_daily(
        generation INTEGER NOT NULL, symbol TEXT NOT NULL, day TEXT NOT NULL,
        source TEXT NOT NULL, close REAL NOT NULL CHECK(close>0), fetched INTEGER NOT NULL,
        PRIMARY KEY(generation,symbol,day,source))""")
    db.execute("""CREATE TABLE IF NOT EXISTS quality_ticks(
        generation INTEGER NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL, role TEXT NOT NULL,
        qty INTEGER NOT NULL, price REAL NOT NULL, quote_ts INTEGER NOT NULL,
        saved INTEGER NOT NULL, through_id INTEGER NOT NULL,
        PRIMARY KEY(generation,day,symbol,role))""")
    db.execute("""CREATE TABLE IF NOT EXISTS quality_jobs(
        generation INTEGER NOT NULL, run_day TEXT NOT NULL, target TEXT NOT NULL,
        attempts INTEGER NOT NULL, started INTEGER NOT NULL, finished INTEGER,
        td_status TEXT NOT NULL, av_status TEXT NOT NULL,
        PRIMARY KEY(generation,run_day))""")


def record_evidence(db, day, holdings, spy, epoch):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_ticks'").fetchone():
        return
    gen = generation(db)
    through = db.execute('SELECT coalesce(max(id),0) FROM transactions').fetchone()[0]
    stamp = int(time.time())
    rows = [(gen, day, h['symbol'], 'position', h['qty'], h['price'], h['quote_ts'], stamp, through)
            for h in holdings if is_close_quote(h['price'], h['quote_ts'], date.fromisoformat(day))]
    if is_close_quote(spy, epoch, date.fromisoformat(day)):
        rows.append((gen, day, 'SPY', 'benchmark', 0, spy, int(epoch), stamp, through))
    db.execute('SAVEPOINT quality_evidence')
    try:
        db.executemany('INSERT OR IGNORE INTO quality_ticks VALUES(?,?,?,?,?,?,?,?,?)', rows)
    except Exception:
        db.execute('ROLLBACK TO quality_evidence')
        raise
    finally:
        db.execute('RELEASE quality_evidence')


def cutoff(at):
    """核价最早在美东次日 06:00，周末不会退回到已确认日期之前。"""
    at = at.astimezone(ET)
    for offset in range(1 if at.hour >= 6 else 2, 13):
        d = at.date() - timedelta(days=offset)
        if is_trading_day(d):
            return d.isoformat()
    return None


def _number(x):
    return type(x) in (int, float) and 0 < x < 1e12 and math.isfinite(x)


def store(db, gen, sym, source, rows, stamp, through):
    if generation(db) != gen:
        raise ValueError('账户代次已变更')
    if not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}',sym) or source not in ('TD','AV'):
        raise ValueError('无法识别核价标的或数据源')
    data = []
    for d, px in rows.items():
        if not _number(px) or date.fromisoformat(d).isoformat() != d:
            raise ValueError('日线格式无效')
        if d <= through and is_trading_day(date.fromisoformat(d)):
            data.append((gen, sym, d, source, px, int(stamp)))
    # 同日同源已确认原价不随后来的复权或上游调整而被覆盖。
    cur = db.executemany("""INSERT INTO quality_daily VALUES(?,?,?,?,?,?)
                           ON CONFLICT(generation,symbol,day,source) DO NOTHING""", data)
    return cur.rowcount


def _daily(db, gen, through):
    prices, checks = defaultdict(dict), defaultdict(dict)
    last = {}
    for sym,d,src,px,stamp in db.execute("""SELECT symbol,day,source,close,fetched FROM quality_daily
                WHERE generation=? AND day<=? ORDER BY day""",(gen,through)):
        if _number(px):
            (prices if src=='TD' else checks)[sym][d] = px
            last[src] = max(last.get(src,0),stamp)
    return prices, checks, last


def _alpha(sym, key):
    """只取未复权日收盘，不解析提示正文，避免把密钥写入日志。"""
    if not key:
        return {}, 'missing_key'
    try:
        r = requests.get('https://www.alphavantage.co/query',
                         params=dict(function='TIME_SERIES_DAILY',symbol=sym,outputsize='compact',apikey=key),
                         timeout=(4,12), allow_redirects=False)
        if r.status_code != 200:
            return {}, 'limited' if r.status_code==429 else 'http_error'
        obj = r.json()
        if 'Information' in obj or 'Note' in obj:
            return {}, 'notice'
        if obj.get('Meta Data',{}).get('2. Symbol') != sym:
            return {}, 'invalid_data'
        result = {}
        for d,item in obj['Time Series (Daily)'].items():
            px = float(item['4. close'])
            if is_trading_day(date.fromisoformat(d)) and _number(px):
                result[d] = px
        return result, 'ok' if result else 'invalid_data'
    except requests.RequestException:
        return {}, 'network_error'
    except (KeyError,ValueError,TypeError,AttributeError,OverflowError):
        return {}, 'invalid_data'


def _needed(db, gen, through):
    """限制重复采集。优先最近交易日，历史缺口仅在可取得的时间窗内补齐。"""
    needed = required_by_day(db, through)
    prices, checks, _ = _daily(db, gen, through)
    todo = {}
    earliest = (date.fromisoformat(through)-timedelta(days=270)).isoformat()
    for day in sorted(needed,reverse=True):
        if day < earliest:
            break
        for symbol in sorted(needed[day]):
            if day not in prices.get(symbol,{}):
                todo[symbol] = day
    target = max(needed,default=None)
    return todo, target if target and target not in checks.get('SPY',{}) else None


def _claim(db, at):
    """同一代次每天最多三轮，间隔至少 1 小时。进程重启后复用已持久化的限额。"""
    at = at.astimezone(ET)
    if not is_trading_day(at.date()) or not (6 <= at.hour < 9 or 18 <= at.hour < 22):
        return None
    through = cutoff(at)
    if not through:
        return None
    day, ts = at.date().isoformat(), int(at.timestamp())
    with db:
        db.execute('BEGIN IMMEDIATE')
        gen = generation(db)
        row = db.execute("""SELECT attempts, started, av_status, td_status FROM quality_jobs
                             WHERE generation=? AND run_day=?""",(gen,day)).fetchone()
        if row and (row[0]>=3 or ts-row[1]<3600):
            return None
        todo, av = _needed(db, gen, through)
        if row and row[3] in ('limited','missing_key'):
            todo = {}
        if not todo and not av:
            return None
        # 每次最多 40 个日线请求和 1 次独立 SPY 抽查。限额错误当天不重试该源。
        if row and row[2] in ('notice','limited','missing_key'):
            av = None
        if not todo and not av:
            return None
        db.execute("""INSERT INTO quality_jobs VALUES (?,?,?,1,?,NULL,'running','running')
            ON CONFLICT(generation,run_day) DO UPDATE SET attempts=attempts+1,started=excluded.started,
            finished=NULL,td_status='running',av_status=excluded.av_status""",(gen,day,through,ts))
        return gen, day, through, list(todo.items())[:40], av, row[2] if row else 'ok', row[3] if row and not todo else 'ok'


def reconcile(at, td_key, av_key):
    with closing(get_db_conn()) as db:
        job = _claim(db, at)
    if not job:
        return False
    gen, day, through, todo, av, av_state, td_state = job
    for sym, earliest in todo:
        span = (date.fromisoformat(through)-date.fromisoformat(earliest)).days
        bars = market_bars.get_daily(sym,td_key,size=30 if span < 22 else 210,adjust='none')
        if not bars:
            td_state = market_bars.last_status() or 'invalid_data'
            if td_state in ('missing_key','limited','network_error'):
                break
            continue
        raw = {r['date']:r['close'] for r in bars if r['date']<=through}
        with closing(get_db_conn()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            store(db, gen, sym, 'TD', raw, int(time.time()), through)
    if av:
        prices,av_state = _alpha('SPY',av_key)
        if prices:
            with closing(get_db_conn()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                store(db,gen,'SPY','AV',prices,int(time.time()),through)
            if av not in prices:
                av_state='pending'
    with closing(get_db_conn()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if generation(db)!=gen:
            return False
        if td_state=='ok' and _needed(db, gen, through)[0]:
            td_state='pending'
        db.execute("""UPDATE quality_jobs SET finished=?,td_status=?,av_status=?
                      WHERE generation=? AND run_day=?""",(int(time.time()),td_state,av_state,gen,day))
    return True


def _loop(td_key,av_key):
    while True:
        try:
            reconcile(now_et(),td_key,av_key)
        except Exception as exc:
            logger.warning('[quality] 盘后核价中断 %s', type(exc).__name__)
        time.sleep(900)


def start_reconciliation(td_key, av_key, *, background=True):
    try:
        with closing(get_db_conn()) as db, db:
            initialize(db)
        if not background:
            return
        threading.Thread(target=_loop,args=(td_key,av_key),daemon=True,name='DailyReconciliation').start()
    except Exception as exc:
        logger.error('[quality] 独立核价不可用 %s',type(exc).__name__)


def _stamp(ts):
    return datetime.fromtimestamp(ts,ET).strftime('%Y-%m-%d %H:%M:%S') if ts else None


def _quotes(db, at):
    result = []
    for sym,price,epoch in db.execute("""SELECT u.symbol,p.price,p.quote_ts FROM (
                SELECT symbol FROM holdings WHERE qty>0 UNION SELECT symbol FROM watchlist
                UNION SELECT symbol FROM pending_orders WHERE status='pending'
            ) u LEFT JOIN prices p ON u.symbol=p.symbol ORDER BY u.symbol"""):
        tick = quote_time(price,epoch)
        age = int(at.timestamp()-tick.timestamp()) if tick else None
        fresh = is_fresh_quote(price,epoch,at)
        if not _number(price):
            status='缺报价'
        elif not tick:
            status='缺来源时间'
        elif age<0:
            status='时间异常'
        elif fresh:
            status='时效合格'
        elif not is_market_open(at):
            status='休市参考'
        else:
            status='超时或非本场'
        result.append(dict(symbol=sym,price=price if _number(price) else None,
                           quote_time=_stamp(tick.timestamp()) if tick else None,
                           age_sec=age,status=status,fresh=fresh))
    return result


def _checks(db,gen,prices,checks,through):
    rows=[]
    conflicts=set()
    def add(day,sym,left,right,source,reference,*,primary=False):
        delta=round(right-left,6) if _number(left) and _number(right) else None
        state='待核' if delta is None else '吻合' if abs(delta)<=.01 else '有差异'
        rows.append(dict(day=day,symbol=sym,source_price=left,check_price=right,
                         source=source,reference=reference,delta=delta,status=state))
        if primary and state=='有差异':
            conflicts.add((sym,day))

    for sym,bars in checks.items():
        for day,price in bars.items():
            if day in prices.get(sym,{}):
                add(day,sym,prices[sym][day],price,'Twelve Data','Alpha Vantage',primary=True)
    # 只有收盘证据可以和当日终值核对，盘中自选价不作基准。
    observed=set()
    for d,s,px,role in db.execute("""SELECT day,symbol,price,role FROM quality_ticks
                                WHERE generation=? ORDER BY day DESC""",(gen,)):
        if role=='benchmark':
            observed.add(d)
        add(d,s,px,prices.get(s,{}).get(d),'Finnhub','Twelve Data')
    for d,px in db.execute("""SELECT date,sp500_close FROM equity_snapshots
                     WHERE source='auto' AND date<=? AND sp500_close>0""",(through,)):
        if d not in observed and d in prices.get('SPY',{}):
            add(d,'SPY',px,prices['SPY'][d],'原快照','Twelve Data')
    return sorted(rows,key=lambda r:r['day'],reverse=True),conflicts


_MESSAGES = dict(ok='已取得日线',missing_key='尚未配置',limited='请求受限',http_error='HTTP 响应异常',
                 invalid_data='响应数据不完整',network_error='网络请求失败',notice='供应商返回提示',
                 pending='仍待日线发布',running='正在对账',invalid_symbol='标的格式异常',api_error='接口返回错误')


def report(db,at):
    if not db.in_transaction:
        db.execute('BEGIN')
    gen = generation(db)
    through = cutoff(at)
    quotes = _quotes(db,at)
    opened = is_market_open(at)
    if not through:
        return dict(ready=False,as_of=None,checked_at=None,quotes=quotes,market_open=opened,
                    sources=[],warnings=['交易日历未覆盖当前时段。'],checks=[],points=[],summary={})
    prices, checks, last = _daily(db,gen,through)
    comparisons, conflicts = _checks(db,gen,prices,checks,through)
    # 第三方复核发生冲突时暂缓该价，仅保留对照记录。
    for sym,d in conflicts:
        prices[sym].pop(d,None)
    data = build_valuation(db,prices,through=through)
    warnings=data['warnings']
    if conflicts:
        warnings.append(f'{len(conflicts)} 组未复权日线相差超过 1 美分，已暂缓使用冲突价。')
    job = db.execute("""SELECT started,finished,td_status,av_status FROM quality_jobs
                    WHERE generation=? ORDER BY run_day DESC LIMIT 1""",(gen,)).fetchone()
    seen = max((r['quote_time'] for r in quotes if r['quote_time']),default=None)
    fresh = sum(r['fresh'] for r in quotes)
    missing = sum(r['quote_time'] is None for r in quotes)
    if missing:
        warnings.append(f'{missing} 个行情缓存缺少有效来源时间，不用于模拟成交。')
    sources=[dict(name='Finnhub',checked_at=seen,
                  ok=(fresh==len(quotes)) if opened and quotes else None,
                  status=('时效合格' if fresh==len(quotes) else '部分缺失或过期') if opened and quotes
                         else '休市' if not opened else '暂无标的',
                  message=f'{fresh}/{len(quotes)} 个报价可用' if opened else '仅供参考，开市后复查行情时效')]
    for idx,src,name in [(2,'TD','Twelve Data'),(3,'AV','Alpha Vantage')]:
        state=job[idx] if job else 'ok' if src in last else 'pending'
        if state=='running' and at.timestamp()-job[0]>1800:
            state='pending'
        count=sum(1 for x in comparisons if x['reference']==name and x['delta'] is not None)
        info='未复权日线' if src=='TD' else f'SPY 配对 {count} 天'
        sources.append(dict(name=name,checked_at=_stamp((job[1] or job[0]) if job else last.get(src)),
                            status=_MESSAGES.get(state,'待复查'),message=info,
                            ok=None if state in ('running','pending') else state=='ok'))
    data.update(ready=bool(data['summary']['usable']),as_of=data['summary']['last_day'] or through,
                checked_at=_stamp(max([*last.values(), (job[1] or job[0]) if job else 0])),
                market_open=opened,quotes=quotes,sources=sources,checks=comparisons)
    return data
