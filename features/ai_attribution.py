"""只读核对 AI 执行日志与成交。人工确认的 AI 建议也计入 AI 成交。

新成交按 transaction_id 核实。旧数据没有外键，要求成交和执行动作互为
唯一候选，不拼合拆单、不用提案猜测。未匹配的交易不能据此判为人工下单。
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from math import fsum, isfinite


_BEIJING = timezone(timedelta(hours=8))
_WINDOW = timedelta(minutes=15)


def _time(value):
    # 旧库两种时间均按北京时间记录，兼容带 UTC 偏移的时间。
    if not isinstance(value, str) or len(value) < 19:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=_BEIJING)
    except (ValueError, OverflowError):
        return None


def _number(value):
    return type(value) in (float, int) and abs(value) < 1e100 and isfinite(value)


def _key(symbol, side, qty, price, total):
    if not isinstance(symbol, str) or not symbol.strip() or side not in ('buy', 'sell'):
        return None
    if type(qty) is not int or not (0 < qty <= 2**31 - 1) or not _number(price) or price <= 0:
        return None
    # 日志内成交额四舍五入至分，成交单价不取整。
    if total is not None and (not _number(total) or abs(qty * price - total) > .0050001):
        return None
    return symbol.strip().upper(), side, qty


def _logs(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(ai_trade_logs)')}
    if not columns:
        return ()
    fields = [name if name in columns else 'NULL'
              for name in ('triggered_at', 'status', 'actions_taken')]
    # patch_ai_logs.py 用流水反向生成的记录不是独立证据。
    tags = ['0']
    if 'raw_reasoning' in columns:
        tags.append("ltrim(raw_reasoning) LIKE '[补录]%'")
    if 'raw_decision' in columns:
        tags.append("instr(raw_decision,'[补录记录]') > 0")
    return db.execute(f"SELECT rowid, {','.join(fields)}, {' OR '.join(tags)} FROM ai_trade_logs")


def _fills(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(transactions)')}
    fields = [name if name in columns else 'NULL'
              for name in ('id', 'symbol', 'type', 'qty', 'price', 'total', 'fee',
                           'created_at', 'note', 'source', 'signal_type')]
    candidates = defaultdict(list)
    count = 0
    for row in db.execute(f"SELECT {','.join(fields)} FROM transactions WHERE type IN ('buy','sell')"):
        count += 1
        txid, symbol, side, qty, price, total, fee, when, note, source, signal = row
        if not isinstance(note, str) or not note.strip().startswith('[AI]'):
            continue
        if source and (not isinstance(source, str) or source.strip().lower() in ('manual', 'limit_order')):
            continue
        key = _key(symbol, side, qty, price, total)
        stamp = _time(when)
        if key and stamp and type(txid) is int and _number(fee) and fee >= 0:
            candidates[key].append((txid, stamp, price, fee, note.strip()[4:].strip(), source, signal))
    return count, candidates


def _matches(action, key, triggered, fills):
    for txid, when, price, fee, reason, source, signal in fills.get(key, ()):
        if 'transaction_id' in action and action['transaction_id'] != txid:
            continue  # 新日志的关联失效时，禁止降级为时间近似匹配。
        if not timedelta(0) <= when - triggered < _WINDOW or abs(price - action['price']) > 1e-8:
            continue
        if action.get('reason') and action['reason'].strip() != reason:
            continue
        if any(action.get(field) and value and action[field].strip().lower() != str(value).strip().lower()
               for field, value in (('source', source), ('signal_type', signal))):
            continue
        # 交易费用以账本为准。
        yield txid, fee


def match_ai_trades(db, *, log_links=None):
    """返回 (可序列化汇总, 流水 ID 集合)。调用方在同一读事务内核对账户。

    coverage_pct 为可归因笔数占全部买卖笔数的百分比。executed_logs 按批次
    计数，只需至少一笔成交得到核对。ambiguous_actions 包含在 unmatched_actions 中。
    """
    total, fills = _fills(db)
    counts = Counter()
    claims = Counter()
    actions = []
    for batch, triggered_at, status, taken, backfilled in _logs(db):
        counts['total_logs'] += 1
        if backfilled:
            counts['backfilled_logs'] += 1
            continue
        if status == 'failed':
            counts['failed_logs'] += 1
            continue
        if status not in ('success', 'partial', 'analysis_only'):
            continue
        try:
            items = json.loads(taken)
        except (ValueError, TypeError, RecursionError):
            items = None
        if not isinstance(items, list):
            counts['malformed_logs'] += 1
            continue
        if not items:
            counts['empty_logs'] += 1
            continue
        if status == 'analysis_only':
            counts['malformed_logs'] += 1
            continue

        triggered = _time(triggered_at)
        malformed = False
        for item in items:
            counts['reported_actions'] += 1
            if not isinstance(item, dict) or triggered is None:
                malformed = True
                continue
            key = _key(item.get('symbol'), item.get('action'), item.get('quantity'),
                       item.get('price'), item.get('total'))
            direct = 'transaction_id' in item
            if (key is None or (direct and (type(item['transaction_id']) is not int or item['transaction_id'] <= 0))
                    or any(item.get(k) is not None and not isinstance(item[k], str)
                           for k in ('reason', 'source', 'signal_type'))):
                malformed = True
                continue
            options = list(_matches(item, key, triggered, fills))
            claims.update(txid for txid, _ in options)
            actions.append((batch, key[1], direct, options))
        counts['malformed_logs'] += int(malformed)

    fees = {}
    executed = set()
    for batch, side, direct, options in actions:
        if not options:
            continue
        if len(options) > 1 or claims[options[0][0]] != 1:
            counts['ambiguous_actions'] += 1
            continue
        txid, fee = options[0]
        fees[txid] = fee
        if log_links is not None:
            log_links[txid] = batch
        executed.add(batch)
        counts['buys' if side == 'buy' else 'sells'] += 1
        counts['direct_matches' if direct else 'legacy_matches'] += 1

    summary = {name: counts[name] for name in (
        'total_logs', 'failed_logs', 'empty_logs', 'malformed_logs', 'backfilled_logs',
        'reported_actions', 'ambiguous_actions', 'buys', 'sells', 'direct_matches', 'legacy_matches')}
    matched = len(fees)
    summary.update(total_trades=total, matched_trades=matched, unmatched_trades=total - matched,
                   coverage_pct=round(100 * matched / total, 2) if total else None,
                   fees=round(fsum(fees.values()), 2), executed_logs=len(executed),
                   unmatched_actions=counts['reported_actions'] - matched)
    return summary, set(fees)


def ai_attribution(db):
    return match_ai_trades(db)[0]


def ai_trade_ids(db):
    return match_ai_trades(db)[1]
