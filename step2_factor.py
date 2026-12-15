"""
Step 2 — 因子：IV Rank（Wheel 卖单门控）

Wheel 以卖为主，只在 IV 相对偏高时卖近端收溢价（VRP / 均值回归文献）。
"""

from __future__ import annotations

import logging

import pandas as pd

from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import CACHE_PATH, OUTPUT_DIR, cache_path_for
from data.cache import load_cache
from data.factors import build_factor_frame

logger = logging.getLogger(__name__)

# 人工审计产物（PROJECT_GUIDE §6.3/§16）：默认不落盘（factor.write_detail_csv），
# 需要单独检查门控合理性时再打开；无程序化读者。
FACTOR_DETAIL_PATH = OUTPUT_DIR / "factor" / "factor_detail.csv"


def run_step2(cfg: dict | None = None, *, cache: dict | None = None, persist: bool = True) -> pd.DataFrame:
    cfg = cfg or load_config()
    factor_cfg = cfg["factor"]

    cache = cache if cache is not None else load_cache(cache_path_for(cfg))
    factor_df = build_factor_frame(cache, cfg)
    iv_rank = factor_df["iv_rank"]
    gate = factor_df["sell_gate"]
    regime = factor_df["regime"]

    if persist and factor_cfg.get("write_detail_csv", False):
        FACTOR_DETAIL_PATH.parent.mkdir(parents=True, exist_ok=True)
        factor_df.to_csv(FACTOR_DETAIL_PATH)
        logger.info(f"因子明细已保存: {FACTOR_DETAIL_PATH}")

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
    return factor_df


if __name__ == "__main__":
    log_setup()
    from step1_data import run_step1
    if not CACHE_PATH.exists():
        run_step1()
    run_step2()
