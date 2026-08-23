"""Step 3 子模块：step3 CLI：读 cache、跑模拟、落盘研究产物"""

from __future__ import annotations

import json
import logging

from backtest.research.factors import build_factor_frame
from common import (
    CACHE_PATH,
    FACTOR_PATH,
    STRATEGY_LEDGER_PATH,
    WEIGHTS_PATH,
    WHEEL_JOURNAL_PATH,
    ensure_output_dirs,
    load_config,
)
from models.perp import btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from step1_data import load_cache
from step2_factor import run_step2
from strategy.tail_engine.orchestrator import latest_target_positions, simulate_wheel_with_tail
from strategy.wheel import PERP_COL, WheelState

logger = logging.getLogger(__name__)


def run_step3(
    cfg: dict | None = None,
    *,
    persist: bool = True,
    return_state: bool = False,
):
    """运行 Wheel + 尾部套保模拟，返回 (positions, journal)。

    persist=True（离线研究默认）落盘 positions/strategy_ledger/wheel_journal；
    persist=False（实盘 run_trade）只计算目标，不覆盖研究产物。phase/regime 由
    调用方从返回的 journal 内存读取，避免依赖被实盘路径跳过写入的 journal 文件。
    return_state=True 时额外返回最终 WheelState 与 wings（P0-5 冷启动 commit）。
    """
    cfg = cfg or load_config()
    if not FACTOR_PATH.exists():
        run_step2(cfg)

    cache = load_cache(CACHE_PATH)
    uc = cache["underlying_close"]
    factor_df = build_factor_frame(cache, cfg)

    sim = simulate_wheel_with_tail(
        cache["snapshots"],
        uc,
        factor_df["iv_rank"],
        factor_df["atm_iv"],
        factor_df["regime"],
        cfg,
        return_ledger=True,
        return_state=return_state,
        delivery_prices=cache.get("delivery_prices"),
    )
    if return_state:
        positions, journal, strategy_ledger, final_st, final_wings = sim
    else:
        positions, journal, strategy_ledger = sim
        final_st, final_wings = None, None

    if persist:
        ensure_output_dirs()
        positions.to_csv(WEIGHTS_PATH)
        strategy_ledger.to_frame().to_csv(STRATEGY_LEDGER_PATH, index=False)
        with open(WHEEL_JOURNAL_PATH, "w", encoding="utf-8") as fh:
            json.dump(journal, fh, indent=2, ensure_ascii=False)

    logger.info("Wheel + 尾部套保 模拟完成")
    logger.info(f"持仓 shape={positions.shape}")
    if persist:
        logger.info(f"策略事件账本: {STRATEGY_LEDGER_PATH}")
    if not journal:
        logger.warning("无交易日（cache 为空），跳过 step3 汇总")
        if return_state:
            return positions, journal, final_st or WheelState(), final_wings or {}
        return positions, journal
    last = journal[-1]
    logger.info(f"阶段: {last['phase']}")
    logger.info(f"溢价池: {last['premium_pool']:.4f} BTC "
          f"(收 {last['premium_earned']:.4f} / 花 {last['premium_spent']:.4f})")
    logger.info(f"维持保证金: {last.get('maintenance_margin_btc', 0):.4f} BTC "
          f"({last.get('mm_pct', 0):.1%} / 上限 {last.get('mm_limit_pct', 0.5):.0%})")
    if last.get("tail_symbol"):
        logger.info(f"尾部套保: {last['tail_symbol']}")

    for act in last.get("wheel_actions", []) + last.get("tail_actions", []):
        logger.info(f"  · {act}")

    latest = latest_target_positions(positions)
    if not latest.empty:
        spec = get_perp_spec(get_perp_symbol(cfg), cfg)
        logger.info("当前持仓:")
        for sym, qty in latest.items():
            if sym == PERP_COL:
                eq = btc_exposure_from_contracts(qty, last["spot"], spec)
                logger.info(f"  多 Perp {qty:.0f} 张 (≈{eq:.4f} BTC)")
            else:
                logger.info(f"  {'卖' if qty < 0 else '买'} {abs(qty):.1f} 张 {sym}")
    if return_state:
        return positions, journal, final_st, final_wings
    return positions, journal
