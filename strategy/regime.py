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
    iv_rank_spike: float = 0.95,
    iv_jump_pct: float = 0.12,
    move_sigmas: float = 2.5,
    daily_return_pct: float | None = None,
    rv_spike_ratio: float = 1.5,
    move_vol_window: int = 20,
) -> pd.Series:
    """
    返回 regime: 'volatile' | 'normal'

    急剧波动（满足任一）：
      - IV 处于回看窗口的极端高位（iv_rank ≥ iv_rank_spike，默认 0.95）
      - IV 单日跳升超过 iv_jump_pct
      - 标的单日涨跌超过 move_sigmas × 此前 move_vol_window 日的日波动（默认 2.5σ）
      - 短期实现波动率相对自身均值飙升

    理论审查 #3：旧阈值 iv_rank ≥ 0.65 与 |日收益| ≥ 3% 都是「常态事件」——分位排名
    近似均匀分布，0.65 按构造就有 ~35% 的天数触发；BTC 日波动 ~3%，3% 约是 1σ。
    两者合起来 volatile 占 34–40% 天数，「急剧波动」并不急剧。现用极端分位 + 按自身
    波动标准化的涨跌幅（σ 用前一日为止的数据，不含当日，避免当日大波动稀释自身）。
    daily_return_pct 是旧绝对阈值（legacy 配置 volatile_daily_move），显式给出时并入。
    """
    ret = underlying_close.pct_change()
    iv_chg = iv_series.pct_change()
    rv = realized_vol(underlying_close, 5)
    rv_ma = rv.rolling(20, min_periods=5).mean()
    trailing_sd = ret.rolling(move_vol_window, min_periods=max(move_vol_window // 2, 2)).std().shift(1)

    volatile = (
        (iv_rank >= iv_rank_spike)
        | (iv_chg >= iv_jump_pct)
        | (ret.abs() >= move_sigmas * trailing_sd)
        | (rv >= rv_ma * rv_spike_ratio)
    )
    if daily_return_pct is not None:
        volatile = volatile | (ret.abs() >= daily_return_pct)
    regime = pd.Series("normal", index=underlying_close.index)
    regime.loc[volatile.fillna(False)] = "volatile"
    return regime
