"""
Step 2 — 因子：IV Rank（Wheel 卖单门控）

Wheel 以卖为主，只在 IV 相对偏高时卖近端收溢价（VRP / 均值回归文献）。
"""

from __future__ import annotations

import logging

import pandas as pd

from common import CACHE_PATH, FACTOR_PATH, ensure_output_dirs, load_config, log_setup
from models.symbols import OptionChainSnapshot
from step1_data import load_cache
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
        spot = underlying_close.loc[date, underlying] if date in underlying_close.index else underlying_close.iloc[-1, 0]
        iv = atm_iv_from_snapshot(snap, float(spot))
        if iv is not None:
            iv_values.append(iv)
            dates.append(date)
    return pd.Series(iv_values, index=dates, name="atm_iv")


def iv_rank_factor(iv_series: pd.Series, window: int = 20) -> pd.Series:
    def _rank(x):
        if len(x) < 2:
            return 0.5
        cur = x.iloc[-1]
        return (x < cur).sum() / (len(x) - 1)
    return iv_series.rolling(window, min_periods=2).apply(_rank, raw=False)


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


def run_step2(cfg: dict | None = None) -> pd.DataFrame:
    cfg = cfg or load_config()
    factor_cfg = cfg["factor"]

    cache = load_cache(CACHE_PATH)
    factor_df = build_factor_frame(cache, cfg)
    iv_rank = factor_df["iv_rank"]
    gate = factor_df["sell_gate"]
    regime = factor_df["regime"]

    ensure_output_dirs()
    factor_df.to_csv(FACTOR_PATH.parent / "factor_detail.csv")
    gate.to_frame("sell_gate").to_csv(FACTOR_PATH)

    n_vol = int((regime == "volatile").sum())
    mean_rank = iv_rank.mean()
    mean_rank_text = f"{mean_rank:.2%}" if pd.notna(mean_rank) else "N/A（历史不足）"
    logger.info(f"IV rank 均值: {mean_rank_text}")
    logger.info(f"可卖日占比: {gate.mean():.1%} (iv_rank >= {factor_cfg.get('iv_rank_min', 0.30):.0%})")
    wheel_cfg = cfg.get("wheel", {})
    total_days = len(regime)
    vol_pct = f"{n_vol / total_days:.1%}" if total_days else "N/A"
    logger.info(f"急剧波动日: {n_vol} 天 ({vol_pct}) → 日权+周期权，日权 ≥{wheel_cfg.get('volatile_daily_take_profit_pct',0.8):.0%} 止盈")
    logger.info(f"平时 → 周期权 ~{wheel_cfg.get('weekly_dte',7)}D，权利金 ≥{wheel_cfg.get('min_sell_premium_btc',0.01)} BTC")
    logger.info(f"因子已保存: {FACTOR_PATH}")
    return factor_df


if __name__ == "__main__":
    log_setup()
    from step1_data import run_step1
    if not CACHE_PATH.exists():
        run_step1()
    run_step2()
