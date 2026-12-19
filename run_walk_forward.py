#!/usr/bin/env python3
"""Walk-forward 研究入口。

用法::

    # 用合成数据导出 bundle 再滚动评估（smoke）
    python run_walk_forward.py --from-synthetic --trading-days 120

    # 用已落盘的历史数据包
    python run_walk_forward.py --bundle /path/to/bundle
"""

from __future__ import annotations

import argparse
import json
import logging

import numpy as np
import pandas as pd

from backtest.metrics import is_smoke_source
from backtest.walk_forward import run_walk_forward
from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import CACHE_PATH, OUTPUT_DIR, ensure_output_dirs
from data.cache import load_cache
from data.historical import (
    HistoricalMarketBundle,
    bundle_from_cache,
    load_bundle,
    prepare_research_bundle_from_cfg,
    save_bundle,
)
from step1_data import generate_synthetic_option_chain

logger = logging.getLogger(__name__)


def _bundle_from_args(args: argparse.Namespace, cfg: dict) -> HistoricalMarketBundle:
    if args.bundle:
        return load_bundle(args.bundle)

    if args.from_synthetic:
        close, snaps = generate_synthetic_option_chain(
            underlying=cfg["universe"][0],
            trading_days=args.trading_days,
            seed=args.seed,
        )
        delivery = close.iloc[:, 0].copy()
        rng = np.random.default_rng(args.seed)
        funding = pd.Series(
            rng.normal(0.0001, 0.00005, len(close)),
            index=close.index,
            name="rate_8h",
        )
        bundle = HistoricalMarketBundle(
            underlying_close=close,
            snapshots=snaps,
            funding_8h=funding,
            delivery_prices=delivery,
            source="synthetic",
            metadata={"note": "walk_forward smoke from synthetic"},
        )
        if args.export_bundle:
            path = save_bundle(bundle, args.export_bundle)
            logger.info("已导出数据包: %s", path)
        return bundle

    if not CACHE_PATH.exists():
        raise SystemExit("无 cache；请先 run_step1，或使用 --from-synthetic / --bundle")
    cache = load_cache(CACHE_PATH)
    return bundle_from_cache(cache, source=str(cache.get("data_source", "cache")))


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward OOS 回测")
    parser.add_argument("--bundle", type=str, default="", help="历史数据包目录")
    parser.add_argument("--from-synthetic", action="store_true", help="用合成数据跑 smoke walk-forward")
    parser.add_argument("--trading-days", type=int, default=120)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--export-bundle", type=str, default="", help="把合成数据导出为 bundle 目录")
    parser.add_argument("--train-days", type=int, default=None)
    parser.add_argument("--test-days", type=int, default=None)
    parser.add_argument("--step-days", type=int, default=None)
    args = parser.parse_args()

    log_setup()
    cfg = load_config()
    bundle = _bundle_from_args(args, cfg)
    # 审计 B-19：快照实际采集时刻须在决策时刻 + 容许延迟之内，同日多快照收口为决策选中的一份；
    # 理论审查 #6：spot 必须是决策时刻价格（在收口后的快照上校验），否则整段回测前视
    bundle, stats = prepare_research_bundle_from_cfg(bundle, cfg)
    logger.info(
        "快照采集时刻校验: %s 日, 相对决策时刻最大延迟 %.0f 分钟, 剔除同日多余快照 %s 份",
        stats["timing_days"], stats["max_delay_minutes"], stats["dropped_snapshots"],
    )
    logger.info(
        "spot 对齐校验: %s 日, 偏差中位数 %.3f%%, 最大 %.3f%%",
        stats["spot_days"], 100 * stats["spot_median"], 100 * stats["spot_max"],
    )
    # 审计 DC2：默认关闭 proxy；synthetic smoke walk-forward 显式开启
    if is_smoke_source(bundle.source):
        cfg.setdefault("backtest", {})["allow_delivery_price_proxy"] = True
    result = run_walk_forward(
        bundle,
        cfg,
        train_days=args.train_days,
        test_days=args.test_days,
        step_days=args.step_days,
    )

    ensure_output_dirs()
    out_dir = OUTPUT_DIR / "backtest" / "walk_forward"
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = result.summary_frame()
    summary.to_csv(out_dir / "folds.csv", index=False)
    if not result.oos_pnl.empty:
        result.oos_pnl.to_csv(out_dir / "oos_pnl.csv")
    with open(out_dir / "aggregate.json", "w", encoding="utf-8") as fh:
        json.dump({**result.aggregate.as_dict(), **result.metadata}, fh, indent=2)

    logger.info("Walk-forward 折数: %s", result.metadata["n_folds"])
    logger.info(
        "OOS 合计 CAGR BTC/USD: %.2f%% / %.2f%%",
        100 * result.aggregate.cagr_btc,
        100 * result.aggregate.cagr_usd,
    )
    logger.info(
        "OOS 最大回撤 BTC/USD: %.2f%% / %.2f%%",
        100 * result.aggregate.max_drawdown_btc,
        100 * result.aggregate.max_drawdown_usd,
    )
    logger.info("产物: %s", out_dir)
    if result.aggregate.mode == "smoke_test":
        logger.warning("当前为 smoke_test 数据源，OOS 数字不作收益结论")


if __name__ == "__main__":
    main()
