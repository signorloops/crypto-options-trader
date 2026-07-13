"""下跌分批卖 Put：7→3→2→1 天（笔记下午 1 §24）。"""

from __future__ import annotations

import pandas as pd


def drawdown_pct(price_history: pd.Series, spot: float, lookback: int = 60) -> float:
    if price_history is None or len(price_history) < 2:
        return 0.0
    hist = price_history.dropna().tail(lookback)
    if hist.empty:
        return 0.0
    peak = float(hist.max())
    if peak <= 0:
        return 0.0
    return (spot - peak) / peak


def drawdown_put_targets(dd: float) -> list[tuple[str, int]]:
    """
    跌幅越深 → 卖更短 DTE Put。
    返回 [(option_type, target_dte), ...]
    """
    if dd > -0.03:
        return []
    if dd <= -0.12:
        return [("P", 1)]
    if dd <= -0.08:
        return [("P", 2), ("P", 3)]
    return [("P", 3), ("P", 7)]
