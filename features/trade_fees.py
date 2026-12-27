"""
features/trade_fees.py — 美股交易费用计算
─────────────────────────────────────────
模拟费用示例，使用 2026 年的固定费率，不随交易日期动态更新。

卖出时收取：
  - SEC Section 31 费：卖出金额 × $20.60 / $1,000,000
  - FINRA TAF：$0.000195 / 股，上限 $9.79 / 笔

买入时：无监管费用（主流零佣金券商）

费率来源：
  - SEC: https://www.finra.org/rules-guidance/notices/information-notice-20260317
    Effective April 4, 2026: $20.60 per million
  - FINRA TAF: https://robinhood.com/us/en/support/articles/trading-fees-on-robinhood/
    Effective January 1, 2026: $0.000195/share, max $9.79
"""

# ── 当前费率常量（如有变化只需改这里）────────────────────────────────
SEC_FEE_RATE    = 20.60 / 1_000_000   # $20.60 per million → per dollar
FINRA_TAF_RATE  = 0.000195            # per share
FINRA_TAF_MAX   = 9.79               # per trade cap


def calc_fees(action: str, qty: int, price: float) -> dict:
    """
    计算单笔交易的监管费用。

    参数：
        action: 'buy' 或 'sell'
        qty:    股数
        price:  成交价格

    返回：
        {
            'sec_fee':   float,   # SEC Section 31 费（卖出才有）
            'taf_fee':   float,   # FINRA TAF（卖出才有）
            'total_fee': float,   # 合计费用
            'breakdown': str,     # 费用明细描述
        }
    """
    if action != 'sell':
        return {
            'sec_fee':   0.0,
            'taf_fee':   0.0,
            'total_fee': 0.0,
            'breakdown': '买入无监管费用',
        }

    notional = price * qty   # 卖出总金额

    # SEC Section 31 费（卖出金额 × 费率，向上取整到分）
    sec_fee = notional * SEC_FEE_RATE
    sec_fee = _round_up_penny(sec_fee)

    # FINRA TAF（每股 × 股数，上限 $9.79，向上取整到分）
    taf_fee = qty * FINRA_TAF_RATE
    taf_fee = min(taf_fee, FINRA_TAF_MAX)
    taf_fee = _round_up_penny(taf_fee)

    total_fee = round(sec_fee + taf_fee, 4)

    breakdown = (
        f"SEC费 ${sec_fee:.4f} (${notional:.2f}×{SEC_FEE_RATE*1e6:.2f}/M) + "
        f"TAF ${taf_fee:.4f} ({qty}股×${FINRA_TAF_RATE}，上限${FINRA_TAF_MAX})"
    )

    return {
        'sec_fee':   round(sec_fee,   4),
        'taf_fee':   round(taf_fee,   4),
        'total_fee': round(total_fee, 4),
        'breakdown': breakdown,
    }


def _round_up_penny(amount: float) -> float:
    """向上取整到最近的分（$0.01）"""
    import math
    return math.ceil(amount * 100) / 100
