"""研究因子：IV Rank / regime / 卖单门控。

审计 #5 收口：因子层在文档分层里位于策略之上、回测之下，此前物理住在
backtest/research/ 导致 strategy⇄backtest 包级环（tail_engine/cli 依赖
backtest.research.factors，walk_forward 又依赖 strategy.tail_engine）。
迁至 data/（仅依赖 models + strategy.regime），两个方向均单向依赖此层。
"""

from __future__ import annotations

import logging

import pandas as pd

from models.symbols import OptionChainSnapshot
from strategy.regime import detect_regime

logger = logging.getLogger(__name__)


def atm_iv_from_snapshot(snap: OptionChainSnapshot, spot: float) -> float | None:
    if not snap.quotes:
        return None
    calls = [q for q in snap.quotes if q.option_type == "C" and q.mark_iv is not None]
    if not calls:
        return None
    nearest_exp = min(q.expiry_str for q in calls)
    atm_calls = [q for q in calls if q.expiry_str == nearest_exp]
    return min(atm_calls, key=lambda q: abs(q.strike - spot)).mark_iv


def compute_iv_series(snapshots: list[OptionChainSnapshot], underlying_close: pd.DataFrame) -> pd.Series:
    underlying = underlying_close.columns[0]
    iv_values, dates = [], []
    for snap in snapshots:
        date = pd.Timestamp(snap.timestamp).tz_localize(None).normalize()
        if date in underlying_close.index:
            spot = float(underlying_close.loc[date, underlying])
        else:
            # 日期不在价格索引（时区/缺口/重复）：用最近的前一个收盘价（as-of），不用 iloc[-1]
            # （后者可能是远未来价，会选错 ATM 行权价、污染 IV 历史），并告警。
            idx = underlying_close.index.searchsorted(date, side="right") - 1
            if idx < 0:
                logger.warning("快照 %s 早于所有收盘价，跳过", date.date())
                continue
            spot = float(underlying_close.iloc[idx, 0])
            logger.warning(
                "快照 %s 不在价格索引，回退到最近收盘价 %s",
                date.date(), underlying_close.index[idx].date(),
            )
        iv = atm_iv_from_snapshot(snap, spot)
        if iv is not None:
            iv_values.append(iv)
            dates.append(date)
    return pd.Series(iv_values, index=dates, name="atm_iv")


def iv_rank_factor(iv_series: pd.Series, window: int = 20) -> pd.Series:
    # 滚动分位（"严格小于当前值的占比"）——作为 IV Rank 的可调代理，非标准 (cur-low)/(high-low)。
    def _rank(x):
        if len(x) < 2:
            return 0.5
        cur = x.iloc[-1]
        below = (x < cur).sum()
        if below == 0 and (x == cur).all():
            # 窗口完全平坦（多为 ffill 重复的停滞 IV）：视为中性 0.5 而非最低 0.0，
            # 避免健康的扁平 IV 被冻住、错误关闭卖单门控（本该收租时不开卖）。
            return 0.5
        return below / (len(x) - 1)
    # min_periods 至少半窗口：min_periods=2 会让序列开头两点产生退化 0/1，
    # 单日上跳即判 volatile 并触发卖单门控；提高门槛让历史不足时 fail-closed（NaN→不开卖）。
    return iv_series.rolling(window, min_periods=max(window // 2, 2)).apply(_rank, raw=False)


def sell_gate(iv_rank: pd.Series, min_rank: float) -> pd.Series:
    return (iv_rank >= min_rank).astype(int)


def build_factor_frame(cache: dict, cfg: dict) -> pd.DataFrame:
    """Build the canonical factor frame consumed by research and strategy."""
    factor_cfg = cfg["factor"]
    underlying_close = cache["underlying_close"]
    snapshots = cache["snapshots"]
    iv_series = compute_iv_series(snapshots, underlying_close)
    aligned_iv = iv_series.reindex(underlying_close.index).ffill()
    iv_rank = iv_rank_factor(
        aligned_iv,
        factor_cfg.get("iv_rank_window", 20),
    )
    gate = sell_gate(iv_rank, factor_cfg.get("iv_rank_min", 0.30))
    regime = detect_regime(
        underlying_close.iloc[:, 0],
        aligned_iv,
        iv_rank,
        iv_rank_spike=factor_cfg.get("volatile_iv_rank", 0.65),
        iv_jump_pct=factor_cfg.get("volatile_iv_jump", 0.12),
        daily_return_pct=factor_cfg.get("volatile_daily_move", 0.03),
    )
    return pd.DataFrame({
        "atm_iv": aligned_iv,
        "iv_rank": iv_rank,
        "sell_gate": gate,
        "regime": regime,
    }, index=underlying_close.index)
