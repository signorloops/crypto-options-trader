"""波动率状态：急剧波动 vs 平时，决定卖日权还是周期权。"""

from __future__ import annotations

import numpy as np
import pandas as pd


def realized_vol(close: pd.Series, window: int = 5) -> pd.Series:
    log_ret = np.log(close / close.shift(1))
    # BTC 7×24：日频年化用 sqrt(365)，不是股市的 sqrt(252)。
    return log_ret.rolling(window, min_periods=2).std() * np.sqrt(365)


def detect_regime(
    underlying_close: pd.Series,
    iv_series: pd.Series,
    iv_rank: pd.Series,
    *,
    iv_rank_spike: float = 0.65,
    iv_jump_pct: float = 0.12,
    daily_return_pct: float = 0.03,
    rv_spike_ratio: float = 1.5,
) -> pd.Series:
    """
    返回 regime: 'volatile' | 'normal'

    急剧波动（满足任一）：
      - IV rank 很高（恐慌定价）
      - IV 单日跳升超过 12%
      - 标的单日涨跌超过 3%
      - 短期实现波动率相对自身均值飙升
    """
    ret = underlying_close.pct_change()
    iv_chg = iv_series.pct_change()
    rv = realized_vol(underlying_close, 5)
    rv_ma = rv.rolling(20, min_periods=5).mean()

    volatile = (
        (iv_rank >= iv_rank_spike)
        | (iv_chg >= iv_jump_pct)
        | (ret.abs() >= daily_return_pct)
        | (rv >= rv_ma * rv_spike_ratio)
    )
    regime = pd.Series("normal", index=underlying_close.index)
    regime.loc[volatile.fillna(False)] = "volatile"
    return regime
