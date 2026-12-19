"""研究因子：IV Rank / regime / 卖单门控。

审计 #5 收口：因子层在文档分层里位于策略之上、回测之下，此前物理住在
backtest/research/ 导致 strategy⇄backtest 包级环（tail_engine/cli 依赖
backtest.research.factors，walk_forward 又依赖 strategy.tail_engine）。
迁至 data/（仅依赖 models + strategy.regime），两个方向均单向依赖此层。
"""

from __future__ import annotations

import logging
from itertools import pairwise
from math import sqrt

import pandas as pd

from config.schema import DEFAULTS, section_default
from data.historical import snapshot_day
from models.option_math import expiry_timestamp_utc
from models.symbols import OptionChainSnapshot
from strategy.regime import detect_regime

logger = logging.getLogger(__name__)


def _expiry_atm_ivs(snap: OptionChainSnapshot, spot: float) -> list[tuple[float, float]]:
    """每个未到期 expiry 的 (年化期限 T, ATM IV)：最近行权价上 C/P mark_iv 的均值。"""
    as_of = pd.Timestamp(snap.timestamp)
    if as_of.tzinfo is None:
        as_of = as_of.tz_localize("UTC")
    by_expiry: dict[str, list] = {}
    for q in snap.quotes:
        if q.mark_iv is not None and q.mark_iv > 0:
            by_expiry.setdefault(q.expiry_str, []).append(q)
    out: list[tuple[float, float]] = []
    for expiry, quotes in by_expiry.items():
        years = (pd.Timestamp(expiry_timestamp_utc(expiry)) - as_of).total_seconds() / (365.0 * 86400.0)
        if years <= 0:
            continue
        atm_strike = min(quotes, key=lambda q: abs(q.strike - spot)).strike
        ivs = [float(q.mark_iv) for q in quotes if q.strike == atm_strike]
        out.append((years, sum(ivs) / len(ivs)))
    return sorted(out)


def atm_iv_from_snapshot(
    snap: OptionChainSnapshot,
    spot: float,
    tenor_days: float | None = 30.0,
) -> float | None:
    """常数期限 ATM IV（硬伤审查 #7）。

    旧实现取「最近到期」的 ATM call IV：最近到期常是 1 天日权，其 IV 受当日事件
    与 gamma 供需主导、逐日跳动 ±20 vol，IV rank / regime 判断被噪声驱动；且期限
    每天在 1 天 ↔ 7 天之间跳。现按总方差 σ²T 在相邻两个到期间线性插值到
    tenor_days（默认 30 天，与 DVOL 同口径）；超出可用期限范围时取最近端点。
    tenor_days 为 None/0 时保留旧「最近到期」口径。
    """
    if not snap.quotes:
        return None
    points = _expiry_atm_ivs(snap, spot)
    if not points:
        return None
    if not tenor_days:
        return points[0][1]
    target = float(tenor_days) / 365.0
    if target <= points[0][0]:
        return points[0][1]
    if target >= points[-1][0]:
        return points[-1][1]
    for (t0, v0), (t1, v1) in pairwise(points):
        if t0 <= target <= t1:
            w0, w1 = v0 * v0 * t0, v1 * v1 * t1
            w = w0 + (w1 - w0) * (target - t0) / (t1 - t0)
            return sqrt(max(w, 0.0) / target)
    return points[-1][1]


def compute_iv_series(
    snapshots: list[OptionChainSnapshot],
    underlying_close: pd.DataFrame,
    *,
    tenor_days: float | None = 30.0,
) -> pd.Series:
    underlying = underlying_close.columns[0]
    iv_values, dates = [], []
    for snap in snapshots:
        date = snapshot_day(snap)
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
        iv = atm_iv_from_snapshot(snap, spot, tenor_days)
        if iv is not None:
            iv_values.append(iv)
            dates.append(date)
    return pd.Series(iv_values, index=dates, name="atm_iv")


def iv_rank_factor(iv_series: pd.Series, window: int = 60) -> pd.Series:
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
    # min_periods：min_periods=2 会让序列开头两点产生退化 0/1，单日上跳即判 volatile
    # 并触发卖单门控；历史不足 min(window, 20) 点时 fail-closed（NaN→不开卖）。
    # 理论审查 #3：窗口从 20 天加长到 60 天——20 天分位衡量的是 IV 的短期动量而非
    # 所处水平（一段长期高波动之后 rank 很快「正常化」）。
    return iv_series.rolling(window, min_periods=max(min(window, 20), 2)).apply(_rank, raw=False)


def sell_gate(iv_rank: pd.Series, min_rank: float) -> pd.Series:
    return (iv_rank >= min_rank).astype(int)


def _rank_iv_series(
    snapshot_iv: pd.Series,
    iv_history: pd.Series | None,
    index: pd.DatetimeIndex,
    source: str,
) -> tuple[pd.Series, str]:
    """IV rank / regime 用的 IV 序列与实际来源。

    dvol：Deribit DVOL 日收盘（cache["iv_history"]，实盘 step1 回填）。与 30 天常数
    期限 ATM IV 同期限，但含翼部（VIX 式），水平略高——故**整条**序列只用一个来源，
    不在同一 rank 窗口里拼接两种口径。auto：DVOL 覆盖最新交易日则用 DVOL，否则快照。
    """
    hist = None
    if isinstance(iv_history, pd.Series) and len(iv_history):
        hist = iv_history.copy()
        hist.index = pd.DatetimeIndex(hist.index).tz_localize(None).normalize()
        hist = hist[~hist.index.duplicated(keep="last")].sort_index()
    use_dvol = source == "dvol" or (
        source == "auto" and hist is not None and len(index) and index[-1] in hist.index
    )
    if use_dvol and hist is not None:
        # 返回完整历史（含早于价格索引的回填段），rank 在全历史上滚动后再对齐
        full_index = hist.index.union(index)
        return hist.reindex(full_index).ffill(), "dvol"
    if source == "dvol":
        logger.warning("factor.iv_rank_source=dvol 但 cache 无 DVOL 历史，回落快照 ATM IV")
    return snapshot_iv.reindex(index).ffill(), "snapshot"


def build_factor_frame(cache: dict, cfg: dict) -> pd.DataFrame:
    """Build the canonical factor frame consumed by research and strategy."""
    factor_cfg = cfg["factor"]
    underlying_close = cache["underlying_close"]
    snapshots = cache["snapshots"]
    iv_series = compute_iv_series(
        snapshots, underlying_close,
        tenor_days=factor_cfg.get("iv_tenor_days", DEFAULTS["factor"]["iv_tenor_days"]),
    )
    aligned_iv = iv_series.reindex(underlying_close.index).ffill()
    rank_iv, _rank_source = _rank_iv_series(
        iv_series,
        cache.get("iv_history"),
        underlying_close.index,
        str(factor_cfg.get("iv_rank_source", DEFAULTS["factor"]["iv_rank_source"])),
    )
    iv_rank = iv_rank_factor(
        rank_iv,
        section_default("factor", "iv_rank_window", factor_cfg),
    ).reindex(underlying_close.index)
    rank_iv = rank_iv.reindex(underlying_close.index)
    gate = sell_gate(iv_rank, section_default("factor", "iv_rank_min", factor_cfg))
    legacy_move = factor_cfg.get("volatile_daily_move")
    if legacy_move is not None:
        logger.warning("factor.volatile_daily_move 是 legacy 绝对阈值（~1σ 即触发），建议改用 volatile_move_sigmas")
    regime = detect_regime(
        underlying_close.iloc[:, 0],
        rank_iv,
        iv_rank,
        iv_rank_spike=section_default("factor", "volatile_iv_rank", factor_cfg),
        iv_jump_pct=section_default("factor", "volatile_iv_jump", factor_cfg),
        move_sigmas=section_default("factor", "volatile_move_sigmas", factor_cfg),
        daily_return_pct=legacy_move,
    )
    return pd.DataFrame({
        "atm_iv": aligned_iv,
        "iv_rank": iv_rank,
        "sell_gate": gate,
        "regime": regime,
    }, index=underlying_close.index)
