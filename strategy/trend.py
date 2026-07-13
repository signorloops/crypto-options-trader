"""单边趋势识别。"""

from __future__ import annotations

import pandas as pd


def detect_trend(
    price_history: pd.Series,
    *,
    lookback: int = 10,
    up_threshold: float = 0.04,
    down_threshold: float = -0.04,
) -> str:
    if price_history is None or len(price_history) < 3:
        return "range"
    hist = price_history.dropna().tail(lookback)
    if len(hist) < 3:
        return "range"
    ret = float(hist.iloc[-1] / hist.iloc[0] - 1.0)
    if ret >= up_threshold:
        return "up"
    if ret <= down_threshold:
        return "down"
    return "range"
