"""Wheel 日决策的价格/波动信号与定仓乘数（审计 #14 合并）。

原先 5 个微模块（trend / vol_attribute / carcass / drawdown_puts /
iv_sizing，各 25-40 行、各只有一个生产调用方 wheel.py）合并为单一
信号模块——它们都是 run_wheel_day 单日决策的纯函数片段，拆散导致
wheel.py 要 import 11 个兄弟模块、测试被迫建专属文件（分裂前零覆盖）。
每个原模块作为一节保留 docstring 与全部行为，仅物理归并。
"""

from __future__ import annotations

import pandas as pd

from models.symbols import OptionChainSnapshot, OptionQuote, spread_or

# ------------------------------------------------------------------
# 趋势（原 strategy/trend.py）
# ------------------------------------------------------------------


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


# ------------------------------------------------------------------
# 波动属性（原 strategy/vol_attribute.py）
# ------------------------------------------------------------------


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


# ------------------------------------------------------------------
# IV 档位与定仓乘数（原 strategy/iv_sizing.py）
# ------------------------------------------------------------------


def iv_percent(iv: float | None, *, default: float = 50.0) -> float:
    """归一化 IV 为百分数：0.65 -> 65；1.2（<5 小数形式）-> 120；None/<=0 返回 default。

    集中于此供 iv_sizing / carcass 共用，避免两处默认值不一致
    （sizing 用 50 中性档、carcass 用 0 不触发捡尸体）。
    """
    if iv is None or iv <= 0:
        return default
    return iv * 100.0 if iv < 5.0 else iv


def iv_contract_multiplier(
    mark_iv: float | None,
    *,
    carcass: bool = False,
    carcass_max_mult: float = 3.0,
) -> float:
    """
    IV 档位（旺老师刻度）→ 卖权张数乘数：
      [0, 30)    → 0.25×
      [30, 50)   → 0.5×
      [50, 80)   → 1.0×
      [80, 250)  → 1.5×
      ≥250 或捡尸体 → carcass_max_mult（默认 3.0×）
    """
    iv = iv_percent(mark_iv)
    if carcass or iv >= 250:
        return carcass_max_mult
    if iv >= 80:
        return 1.5
    if iv >= 50:
        return 1.0
    if iv >= 30:
        return 0.5
    return 0.25


# ------------------------------------------------------------------
# 下跌分批卖 Put（原 strategy/drawdown_puts.py）
# ------------------------------------------------------------------


def drawdown_pct(price_history: pd.Series, spot: float, lookback: int = 252) -> float:
    # 用较长窗口（约 1 年）近似持久高水位：纯 60 日 trailing 会遗忘更早的高点，
    # 在长熊市中把仍深的回撤读成浅回撤、欠套保。历史不足时 tail 自然取全部可用。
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


# ------------------------------------------------------------------
# 捡尸体子模式（原 strategy/carcass.py）
# ------------------------------------------------------------------


def quote_spread_pct(q: OptionQuote) -> float:
    # 缺簿视为最紧（0.0）：detect_carcass 不会因无盘口而误判为捡尸体。
    return spread_or(q, 0.0)


def detect_carcass(
    snap: OptionChainSnapshot,
    spot: float,
    atm_iv: float | None,
    *,
    iv_min_pct: float = 100.0,
    spread_min_pct: float = 0.08,
) -> bool:
    """盘口薄 + ATM IV 极高 → 捡尸体模式。"""
    if iv_percent(atm_iv, default=0.0) < iv_min_pct:
        return False
    if not snap.quotes:
        return False
    near = sorted(
        [q for q in snap.quotes if q.option_type == "P" and q.dte <= 7],
        key=lambda q: abs(q.strike - spot),
    )
    if not near:
        return False
    return quote_spread_pct(near[0]) >= spread_min_pct


def carcass_min_premium(base_min: float, *, relax_factor: float = 0.5) -> float:
    return base_min * relax_factor
