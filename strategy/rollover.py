"""挪仓三判断：盘口 / 定价 / 刷到钱。"""

from __future__ import annotations

from models.symbols import OptionQuote
from models.symbols import quote_spread_pct as _raw_spread


def quote_spread_pct(q: OptionQuote) -> float:
    # 缺簿视为最宽（1.0）：should_roll_tail 不会在无盘口时误判可滚动。
    spread = _raw_spread(q)
    return 1.0 if spread is None else spread


def should_roll_tail(
    current: OptionQuote,
    candidate: OptionQuote,
    premium_balance: float,
    roll_cost: float,
    *,
    max_spread_pct: float = 0.12,
    min_premium_buffer: float = 0.0,
    expensive_mult: float = 2.5,
) -> tuple[bool, str]:
    """
    尾部 Put 滚动前检查（笔记：挪仓看盘口、期限结构、账本）。
    """
    if quote_spread_pct(candidate) > max_spread_pct:
        return False, "目标腿盘口太薄"
    if roll_cost > premium_balance + min_premium_buffer:
        return False, "溢价池不够付滚动成本"
    # 同口径定价判断：候选（~60D）与现腿（近到期、已衰减）期限不同，原始 BTC 价格
    # 不可比（远期天然比近到期腿贵，旧实现因此几乎永不滚动）；改用期限无关的隐含
    # 波动率识别真正异常贵的候选。IV 缺失则跳过该判断，由盘口/资金两道闸把关。
    if candidate.mark_iv and current.mark_iv:
        if candidate.mark_iv > current.mark_iv * expensive_mult:
            return False, "远期隐含波动率过贵"
    return True, "盘口/定价/资金 OK"
