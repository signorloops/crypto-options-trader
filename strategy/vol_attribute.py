"""波动属性：短周期震荡偏日权，中长周期偏周期权（笔记 1h↔日、4h↔周）。"""

from __future__ import annotations

import pandas as pd


def vol_tenor_bias(
    price_history: pd.Series,
    *,
    short_window: int = 5,
    long_window: int = 20,
    daily_ratio: float = 1.35,
) -> str:
    """
    返回 daily | weekly | both
    短期实现波动 / 长期实现波动 高 → 偏日权。
    """
    if price_history is None or len(price_history) < long_window + 2:
        return "both"
    s = price_history.dropna()
    if len(s) < long_window + 2:
        return "both"
    ret = s.pct_change().dropna()
    rv_s = float(ret.tail(short_window).std())
    rv_l = float(ret.tail(long_window).std())
    if rv_l <= 0:
        return "both"
    if rv_s / rv_l >= daily_ratio:
        return "daily"
    if rv_s / rv_l <= 1.0 / daily_ratio:
        return "weekly"
    return "both"


def prefer_tenor(tenor: str, bias: str) -> bool:
    if bias == "both":
        return True
    return tenor == bias
