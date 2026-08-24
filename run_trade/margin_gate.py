"""实盘保证金投影闸门。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import simulate_portfolio_mm
from models.margin import margin_config_from_dict

logger = logging.getLogger(__name__)


def _projected_margin_allowed(
    cfg: dict,
    *,
    execute: bool,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    summary: dict | None,
    target: dict[str, float],
    current: dict[str, float] | None = None,
    regime: str,
) -> bool:
    if summary is None:
        return True
    projected_mm = simulate_portfolio_mm(
        rebalancer.rest,
        rebalancer.currency,
        target,
        spec=perp.spec,
    )
    if projected_mm is None:
        message = "无法取得 Deribit 目标组合 projected maintenance margin"
        if execute:
            logger.warning(f"{message}，拒绝执行")
            return False
        logger.warning(f"警告: {message}")
        return True

    # 非空组合却返回 <=0：API 异常（rate-limit 截断 / simulated_positions 未识别 / 接口 bug），
    # 不得放行（审计 D5）——否则真实高 MM 组合越过上限被静默执行。
    # 带 divergence 容差的 portfolio_mm_btc（deribit/portfolio_margin.py）是独立防线但
    # 本调用点无 strategy shorts/tail 上下文，此处先做下界合理性 fail-closed。
    target_has_positions = any(abs(float(v)) > 1e-9 for v in target.values())
    if target_has_positions and projected_mm <= 0:
        message = "目标组合非空但 projected MM<=0（疑似 API 异常）"
        if execute:
            logger.warning(f"{message}，拒绝执行")
            return False
        logger.warning(f"警告: {message}")
        return True

    equity = float(summary["equity"])
    limit = margin_config_from_dict(cfg).max_mm_pct_for(regime)
    projected_pct = projected_mm / equity if equity > 0 else float("inf")
    logger.info(f"目标组合 MM: {projected_mm:.6f} BTC ({projected_pct:.1%} / 上限 {limit:.0%})")
    if projected_pct <= limit:
        return True

    # 净减仓调仓（每个 symbol |target| ≤ |current| 且至少一个严格减小）降风险，
    # 即使目标组合 MM 仍超 new_risk 上限也应放行——否则账户卡在风险状态（P1-12）。
    if current:
        reduces_risk = all(
            abs(float(target.get(sym, 0.0))) <= abs(float(cur)) + 1e-9
            for sym, cur in current.items()
        ) and any(
            abs(float(target.get(sym, 0.0))) < abs(float(cur)) - 1e-9
            for sym, cur in current.items()
        )
        if reduces_risk:
            logger.info("目标组合为净减仓（降风险），越过 new_risk 上限放行")
            return True

    logger.warning("目标组合超过真实账户 MM 上限，拒绝执行")
    return False
