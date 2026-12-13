"""实盘下单前的风险闸门。

两道独立检查（2026-12 硬伤审查 #1，ADR D-6）：

1. 压力损失预算——本地持有期崩盘情景损失 / 权益 ≤ 策略容许上限
   （max(new_risk_limit, emergency_reduce_limit)，与 size_short_leg 的 cap 一致：
   策略本身负责 new_risk 门控，此处是对模型/状态漂移的兜底）。
2. 交易所保证金可行性——Deribit simulate_portfolio 维持保证金 / 权益 ≤
   margin.exchange_mm_limit。API 不可用 / 非空组合返回 ≤0 → fail-closed。

任一不过 → 仅当目标是「净减仓」（每条腿只减不加、不拆多头保护翼、不跨零反手）
时放行（P1-12：账户不得卡在风险状态）。
"""

from __future__ import annotations

import logging

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import PortfolioRisk, portfolio_risk_btc, simulate_portfolio_mm
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.margin import ShortLegRef, margin_config_from_dict, stress_legs_from_positions
from strategy.tail_engine.state import _primary_wing

logger = logging.getLogger(__name__)


def _target_risk(
    cfg: dict,
    *,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    target: dict[str, float],
    strategy: dict | None,
    spot: float | None,
    now: pd.Timestamp | None = None,
) -> PortfolioRisk:
    """目标组合的压力损失 + 交易所 MM。

    有 strategy 时沿用已序列化腿；strategy 为空（如 --adopt-state 当天）但 spot 可用时，
    按目标仓位合约解析并用 stress_vol_floor 估算压力损失，不再只靠交易所 MM 护航。
    """
    if spot is None or float(spot) <= 0:
        exchange = simulate_portfolio_mm(rebalancer.rest, rebalancer.currency, target, spec=perp.spec)
        return PortfolioRisk(stress_btc=0.0, exchange_mm_btc=exchange)
    mc = margin_config_from_dict(cfg)
    if strategy:
        st, wings = strategy_from_dict(strategy)
        shorts = [ShortLegRef(quote=leg.quote, contracts=leg.contracts) for leg in st.shorts]
        tail, tail_contracts, extra = _primary_wing(wings)
    else:
        shorts, _, tail, tail_contracts, extra = stress_legs_from_positions(
            target,
            spot=float(spot),
            now=pd.Timestamp.now(tz="UTC") if now is None else now,
            mc=mc,
        )
    return portfolio_risk_btc(
        shorts,
        target,
        spot=float(spot),
        tail=tail,
        tail_contracts=tail_contracts,
        extra_longs=extra,
        spec=perp.spec,
        mc=mc,
        rest=rebalancer.rest,
        currency=rebalancer.currency,
    )


def _only_reduces_risk(current: dict[str, float], target: dict[str, float]) -> bool:
    """净减仓判定：遍历 current ∪ target（目标里新开的合约也要查）。

    多头期权（current>0 且非 PERP_COL）的减少 = 拆保护翼，不算降风险；
    Perp 多空减仓仍视作降风险。
    """

    def _leg_only_reduces(sym: str) -> bool:
        cur = float(current.get(sym, 0.0))
        tgt = float(target.get(sym, 0.0))
        if sym not in current:
            return abs(tgt) <= 1e-9  # 新符号：必须为 0 才不算加仓
        if abs(tgt) > abs(cur) + 1e-9:
            return False  # 加仓
        if abs(tgt) > 1e-9 and (cur > 0) != (tgt > 0):
            return False  # 跨零反手不算减仓
        return not (cur > 1e-9 and sym != PERP_COL and abs(tgt) < abs(cur) - 1e-9)

    return all(_leg_only_reduces(sym) for sym in set(current) | set(target)) and any(
        abs(float(target.get(sym, 0.0))) < abs(float(cur)) - 1e-9 for sym, cur in current.items()
    )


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
    now: pd.Timestamp | None = None,
) -> bool:
    """下单前闸门：压力损失预算 + 交易所保证金可行性，见模块 docstring。"""
    if summary is None:
        return True

    def _fail_closed(message: str) -> bool:
        if execute:
            logger.warning(f"{message}，拒绝执行")
            return False
        logger.warning(f"警告: {message}")
        return True

    risk = _target_risk(
        cfg, rebalancer=rebalancer, perp=perp, target=target, strategy=strategy, spot=spot, now=now,
    )
    if risk.exchange_mm_btc is None:
        return _fail_closed("无法取得 Deribit 目标组合 projected maintenance margin")
    # 非空组合却返回 <=0：API 异常（rate-limit 截断 / simulated_positions 未识别 / 接口 bug），
    # 不得放行（审计 D5）——否则真实高 MM 组合越过上限被静默执行。
    target_has_positions = any(abs(float(v)) > 1e-9 for v in target.values())
    if target_has_positions and risk.exchange_mm_btc <= 0:
        return _fail_closed("目标组合非空但 projected MM<=0（疑似 API 异常）")

    mc = margin_config_from_dict(cfg)
    equity = float(summary["equity"])

    def _pct(value: float) -> float:
        return value / equity if equity > 0 else float("inf")

    stress_limit = mc.effective_mm_cap_for(regime)
    mm_limit = mc.exchange_mm_limit
    stress_pct = _pct(risk.stress_btc) if risk.stress_btc > 0 else 0.0
    mm_pct = _pct(risk.exchange_mm_btc) if risk.exchange_mm_btc > 0 else 0.0
    logger.info(
        f"目标组合 压力损失: {risk.stress_btc:.6f} BTC ({stress_pct:.1%} / 上限 {stress_limit:.0%})；"
        f"交易所 MM: {risk.exchange_mm_btc:.6f} BTC ({mm_pct:.1%} / 上限 {mm_limit:.0%})"
    )
    breaches = []
    if stress_pct > stress_limit + 1e-12:
        breaches.append("压力损失超预算")
    if mm_pct > mm_limit + 1e-12:
        breaches.append("交易所维持保证金超上限")
    if not breaches:
        return True

    if current and _only_reduces_risk(current, target):
        logger.info(f"目标组合为净减仓（降风险），越过上限放行：{'；'.join(breaches)}")
        return True

    logger.warning(f"目标组合{'；'.join(breaches)}，拒绝执行")
    return False
