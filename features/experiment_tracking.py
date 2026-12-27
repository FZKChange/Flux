"""主账户完成收盘后，以低频率补存卖出股票的后续价格。网络等待不持有写锁。"""
from contextlib import closing
from datetime import date, timedelta
import json
import logging
import re
import time

from database import get_db_conn
from features.account_ops import generation
from features.decision_windows import _stamp, _targets
from features.quote_rules import is_close_quote

logger = logging.getLogger(__name__)


def needed(db, gen, day):
    stamp = day.isoformat()
    current = db.execute('SELECT payload FROM experiment_days WHERE generation=? AND day=?',
                         (gen, stamp)).fetchone()
    if not current:
        return []
    have = set(json.loads(current[0])['marks'])
    have.update(r[0] for r in db.execute('SELECT symbol FROM experiment_marks WHERE generation=? AND day=?',
                                        (gen, stamp)))
    # 最近二十个交易日内卖出的标的，含手动和挂单卖出。持仓已有有效收盘报价时不重复取价。
    start = db.execute('SELECT min(day) FROM experiment_days WHERE generation=?', (gen,)).fetchone()[0]
    found = set()
    for symbol, ts in db.execute("SELECT symbol,created_at FROM transactions WHERE type='sell' AND created_at>=?",
                                 ((day - timedelta(days=60)).isoformat(),)):
        if symbol in have or not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', symbol or ''):
            continue
        at = _stamp(ts)
        if at and start < at.date().isoformat() and at.date() <= day <= _targets(at.date()).get(20, date.max):
            found.add(symbol)
    return sorted(found)


def track_sold(day, fetch, pause=time.sleep):
    try:
        with closing(get_db_conn()) as db:
            db.execute('BEGIN')
            gen = generation(db)
            todo = needed(db, gen, day)
        for sym in todo:
            pause(1.25)
            try:
                quote = fetch(sym)
                if not isinstance(quote, dict) or not is_close_quote(quote.get('c'), quote.get('t'), day):
                    logger.warning('[experiments] %s 卖后标的缺有效收盘价', day)
                    continue
                with closing(get_db_conn()) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    if generation(db) != gen:
                        return
                    db.execute('INSERT OR IGNORE INTO experiment_marks VALUES(?,?,?,?,?)',
                               (gen, day.isoformat(), sym, float(quote['c']), int(quote['t'])))
            except Exception as exc:
                logger.warning('[experiments] %s 卖后报价未保存 %s', day, type(exc).__name__)
    except Exception as exc:
        logger.error('[experiments] %s 卖后跟踪不可用 %s', day, type(exc).__name__)
