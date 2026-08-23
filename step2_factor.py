"""
Step 2 — 因子：IV Rank（Wheel 卖单门控）

Wheel 以卖为主，只在 IV 相对偏高时卖近端收溢价（VRP / 均值回归文献）。
"""

from __future__ import annotations

import logging

import pandas as pd

from backtest.research.factors import build_factor_frame
from common import CACHE_PATH, FACTOR_PATH, ensure_output_dirs, load_config, log_setup
from models.symbols import OptionChainSnapshot
from step1_data import load_cache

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
