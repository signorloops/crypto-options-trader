"""期权成交净现金流的唯一实现。

此前 run_trade/live_state._option_cashflow 与
execution/strategy_state.apply_fills_to_premium 各持一份手写公式且过滤条件
已分叉（空 instrument / PERP_COL 只有策略池侧排除）——两侧口径不一致正是
审计 C5 交叉校验要抓的不一致，收口到本模块（以更严的过滤为准）。
"""

from __future__ import annotations

from models.instruments import PERP_COL


def option_fill_cashflow(fill: dict) -> float | None:
    """单笔期权成交的净现金流；非期权成交返回 None（调用方跳过）。

    净额 = 权利金方向 × 数量 × 均价 − 交易所手续费。
    永续（-PERPETUAL 后缀 / PERP_COL 合成列）与空 instrument 不属于期权成交。
    """
    instrument = str(fill.get("instrument", ""))
    if not instrument or instrument.endswith("-PERPETUAL") or instrument == PERP_COL:
        return None
    signed = -1.0 if fill.get("action") == "buy" else 1.0
    gross = (
        signed
        * float(fill.get("filled_amount", 0.0) or 0.0)
        * float(fill.get("average_price", 0.0) or 0.0)
    )
    fee = abs(float(fill.get("fee", 0.0) or 0.0))
    return gross - fee
