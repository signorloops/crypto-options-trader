"""实盘保证金投影闸门。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import portfolio_mm_btc, simulate_portfolio_mm
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.margin import ShortLegRef, margin_config_from_dict
from models.symbols import OptionQuote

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
    strategy: dict | None = None,
    spot: float | None = None,
) -> bool:
    """下单前的 MM 闸门。

    strategy+spot 提供时（审计 #9）：走 portfolio_mm_btc——本地 span 模型
    与交易所 simulate_portfolio 双算，分歧超 pm_divergence_tolerance 时
    fail-closed 取保守上界。此前该防线只在 --account 展示路径生效，
    下单那一刻本地模型（定仓依据）与交易所 PM 的分歧永远不被发现。
    """
    if summary is None:
        return True

    shorts: list[ShortLegRef] = []
    tail: OptionQuote | None = None
    tail_contracts = 0.0
    if strategy and spot is not None:
        st, wings = strategy_from_dict(strategy)
        shorts = [ShortLegRef(quote=leg.quote, contracts=leg.contracts) for leg in st.shorts]
        # 主 wing（对冲腿）取第一个非零方向
        for _side, (quote, qty) in wings.items():
            if abs(qty) > 1e-9:
                tail, tail_contracts = quote, qty
                break

    projected_mm: float | None
    if shorts or (tail is not None):
        projected_mm, source = portfolio_mm_btc(
            shorts,
            target,
            spot=float(spot),
            tail=tail,
            tail_contracts=tail_contracts,
            spec=perp.spec,
            mc=margin_config_from_dict(cfg),
            rest=rebalancer.rest,
            currency=rebalancer.currency,
        )
        if source == "pm_divergence_conservative":
            logger.warning(
                "本地 MM 模型与交易所 API 分歧超容差，已取保守上界（审计 #9 接线）"
            )
    else:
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

    # 净减仓调仓降风险，即使目标组合 MM 仍超 new_risk 上限也应放行——否则账户
    # 卡在风险状态（P1-12）。判定必须遍历 current ∪ target：旧实现只看 current
    # 的 symbol，目标里新开的合约完全不被检查；且平掉多头保护翼也被算作降风险，
    # 实际是拆对冲、MM 上升。多头期权（current>0 且非 PERP_COL）的减少不算降
    # 风险；Perp 多空减仓仍可视作降风险。
    if current:

        def _leg_only_reduces(sym: str) -> bool:
            cur = float(current.get(sym, 0.0))
            tgt = float(target.get(sym, 0.0))
            if sym not in current:
                # 新符号（目标里新开的合约）：必须为 0 才不算加仓
                return abs(tgt) <= 1e-9
            if abs(tgt) > abs(cur) + 1e-9:
                return False  # 加仓
            if abs(tgt) > 1e-9 and (cur > 0) != (tgt > 0):
                return False  # 跨零反手不算减仓
            # 多头期权减少 = 拆保护翼，不是降风险（Perp 多空减仓除外）
            return not (cur > 1e-9 and sym != PERP_COL and abs(tgt) < abs(cur) - 1e-9)

        reduces_risk = all(
            _leg_only_reduces(sym) for sym in set(current) | set(target)
        ) and any(
            abs(float(target.get(sym, 0.0))) < abs(float(cur)) - 1e-9
            for sym, cur in current.items()
        )
        if reduces_risk:
            logger.info("目标组合为净减仓（降风险），越过 new_risk 上限放行")
            return True

    logger.warning("目标组合超过真实账户 MM 上限，拒绝执行")
    return False
