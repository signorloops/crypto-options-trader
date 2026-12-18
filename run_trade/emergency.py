"""降风险通道：状态核对拒绝按策略决策时，仍按交易所实际仓位做紧急减仓（审查 P1-1 ③）。

背景：``_resolve_strategy_target`` 在本地状态 / committed strategy 与交易所不一致、
自动收敛失败、行情数据缺失等情况下拒绝据此决策——拒绝发生在 ``propose_live_day``
之前，策略内唯一的自动去风险机制（strict 下 ``_apply_margin_controls`` 的
force-reduce）也一起停摆，账户停在当时的仓位上，``--monitor`` 只告警。

入口范围（复审 B1）：只有 ``run_trade.state_errors.StateConsistencyError``
（状态不一致 / 自动收敛失败）会进本通道。propose 阶段的行情、快照、交割价、策略内部
异常，以及行情不可用（``MarketDataUnavailable``）都不进——一次瞬时 API 或数据故障
不得变成真实买回。

本通道不读任何本地策略状态，只用交易所实时仓位：

1. 压力损失与 ``--monitor`` 同口径（``stress_legs_from_positions`` +
   ``estimate_portfolio_mm``，已交割期权忽略，优先用当日快照的 mark）；
2. 压力损失 / 权益 ≤ ``margin.emergency_reduce_limit`` → 什么都不做；
3. 超线 → 与 ``_force_reduce_margin`` 同一规则贪心挑短腿：只挑「买回后压力确实
   下降」的腿，日权优先、市值大者优先，整腿买回，直到不超线或无腿可买；
4. 目标 = 其余仓位不变、选中的短腿归零。下单前再核一遍计划：只允许 Phase A
   （reduce_only 买回短腿）订单，出现任何其他订单即放弃执行。Perp 一律不动
   （缩减空 perp 会让 Put 失去 USD 覆盖，需要策略上下文，留给人工）；
5. 下单前将带唯一编号的意图写入独立日志，返回后追加同号结果并记账。
   未完成意图或未核对结果阻止自动决策，须核实补齐后人工 ``--adopt-state``。

不经过 ``_projected_margin_allowed``：目标按构造只减不加（第 4 步校验），而交易所
simulate_portfolio 不可用时闸门连纯减仓也拦（审查 P2-2），不能让降风险通道被它卡住。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

import pandas as pd

from config.loader import live_config_hash
from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.live_state import EMERGENCY_INTENT_KIND, EMERGENCY_JOURNAL_VERSION, append_emergency_event
from models.instruments import PERP_COL
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    stress_legs_from_positions,
)
from models.option_math import DEFAULT_DECISION_HOUR_UTC, dte_at
from models.perp import InversePerpSpec, get_perp_spec, get_perp_symbol
from models.symbols import OptionQuote
from run_trade.session import _actual_positions, persist_emergency_fills
from strategy.tail_engine.orchestrator import resolve_decision_snapshot

logger = logging.getLogger(__name__)


@dataclass
class EmergencyPlan:
    stress_btc: float
    stress_pct: float
    limit_pct: float
    after_btc: float
    after_pct: float
    buybacks: dict[str, float] = field(default_factory=dict)  # 合约 → 买回张数
    option_target: dict[str, float] = field(default_factory=dict)

    @property
    def breached(self) -> bool:
        return self.stress_pct > self.limit_pct + 1e-12


def plan_emergency_buybacks(
    positions: Mapping[str, float],
    *,
    equity: float,
    spot: float,
    now: pd.Timestamp,
    mc: MarginConfig,
    spec: InversePerpSpec,
    quotes: Mapping[str, OptionQuote] | None = None,
    daily_max_dte: int = 3,
) -> EmergencyPlan:
    """纯函数：按实际仓位估算压力损失；超紧急线时选出要整腿买回的短腿。"""
    shorts, perp_contracts, tail, tail_qty, extra = stress_legs_from_positions(
        positions, spot=spot, now=now, mc=mc, quotes=quotes,
    )

    def stress(legs: list[ShortLegRef]) -> float:
        return estimate_portfolio_mm(
            legs, spot=spot, perp_contracts=perp_contracts, tail=tail,
            tail_contracts=tail_qty, extra_longs=extra, spec=spec, mc=mc,
        )

    def pct(value: float) -> float:
        return value / equity if equity > 0 else float("inf")

    before = stress(shorts)
    limit = float(mc.emergency_reduce_limit)
    remaining = list(shorts)
    current = before
    chosen: dict[str, float] = {}
    valuation_date = pd.Timestamp(now).date()
    while pct(current) > limit + 1e-12 and remaining:
        reducing = []
        for leg in remaining:
            without = stress([other for other in remaining if other is not leg])
            if without < current - 1e-12:
                reducing.append((leg, without))
        if not reducing:
            break
        leg, without = max(
            reducing,
            key=lambda item: (
                1 if dte_at(item[0].quote.expiry_str, valuation_date) <= daily_max_dte else 0,
                float(item[0].quote.mark) * float(item[0].contracts),
            ),
        )
        remaining = [other for other in remaining if other is not leg]
        chosen[leg.quote.raw_symbol] = chosen.get(leg.quote.raw_symbol, 0.0) + float(leg.contracts)
        current = without

    target = {
        sym: (0.0 if sym in chosen else float(qty))
        for sym, qty in positions.items()
        if sym != PERP_COL and abs(float(qty)) > 1e-9
    }
    return EmergencyPlan(
        stress_btc=before,
        stress_pct=pct(before),
        limit_pct=limit,
        after_btc=current,
        after_pct=pct(current),
        buybacks=chosen,
        option_target=target,
    )


def _decision_quotes(cfg: dict, cache: dict | None, decision_date: str) -> dict[str, OptionQuote] | None:
    if not cache:
        return None
    try:
        hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
        snap, _ts = resolve_decision_snapshot(cache["snapshots"], decision_date, hour, on_missing="raise")
    except Exception as exc:  # 快照缺失时退回 stress_vol_floor 的 BS 估值
        logger.warning(f"降风险通道取不到当日快照，按 stress_vol_floor 估值: {exc}")
        return None
    return {quote.raw_symbol: quote for quote in snap.quotes}


def emergency_reduce_on_refusal(
    cfg: dict,
    *,
    execute: bool,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    summary: dict | None,
    actual: dict[str, float] | None,
    cache: dict | None,
    decision_date: str,
    reason: str,
    now: pd.Timestamp | None = None,
) -> EmergencyPlan | None:
    """见模块 docstring。返回评估结果（无交易所仓位 / 权益时 None）。"""
    if actual is None or summary is None:
        logger.warning("降风险通道：取不到交易所仓位或权益，无法评估")
        return None
    equity = float(summary.get("equity", 0.0) or 0.0)
    try:
        spot = float(cache["underlying_close"].iloc[-1, 0]) if cache else 0.0
    except Exception:
        spot = 0.0
    # 审计 B-09：NaN 不满足 <=0，非有限的权益 / spot 会让压力比例恒不超线
    if not math.isfinite(equity) or equity <= 0 or not math.isfinite(spot) or spot <= 0:
        logger.warning(f"降风险通道：权益或 spot 不可用（equity={equity!r}, spot={spot!r}），无法评估")
        return None
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    mc = margin_config_from_dict(cfg)
    plan = plan_emergency_buybacks(
        actual,
        equity=equity,
        spot=spot,
        now=now,
        mc=mc,
        spec=getattr(perp, "spec", None) or get_perp_spec(get_perp_symbol(cfg), cfg),
        quotes=_decision_quotes(cfg, cache, decision_date),
        daily_max_dte=int(cfg.get("wheel", {}).get("daily_max_dte", 3)),
    )
    headline = (
        f"降风险通道：按交易所实际仓位估算压力损失 {plan.stress_btc:.6f} BTC = {plan.stress_pct:.1%} 权益"
        f"（紧急线 {plan.limit_pct:.0%}）"
    )
    if not plan.breached:
        logger.info(headline + "，未超线，不减仓")
        return plan
    if not plan.buybacks:
        logger.error(headline + "，超线但没有能降压的短腿可买回（需人工处置，perp 不在本通道范围内）")
        return plan
    logger.error(
        headline + f"，超线 → 买回 {plan.buybacks}，预计降到 {plan.after_pct:.1%}"
        + ("" if plan.after_pct <= plan.limit_pct + 1e-12 else "（买回全部可降压短腿后仍超线，需人工处置）")
    )
    if not execute:
        logger.warning("plan 模式：降风险通道只评估、不下单")
        return plan

    order_plan = rebalancer.plan_rebalance(plan.option_target)
    for order in order_plan.orders:
        px = f" @ {order.limit_price:.6f}" if order.limit_price else ""
        logger.info(f"  [降风险] {order.phase} {order.action} {order.amount:.1f} {order.instrument}{px}")
    unsafe = [
        order for order in order_plan.orders
        if not (order.phase == "A" and order.action == "buy" and order.reduce_only)
    ]
    audit = {
        "kind": "emergency_reduce",
        "config_hash": live_config_hash(cfg),
        "decision_date": decision_date,
        "reason": reason,
        "stress_pct": plan.stress_pct,
        "limit_pct": plan.limit_pct,
        "buybacks": dict(plan.buybacks),
    }
    if unsafe or not order_plan.orders:
        detail = "计划含非买回订单 " + ", ".join(f"{o.phase}:{o.action} {o.instrument}" for o in unsafe) \
            if unsafe else "计划为空（" + "; ".join(order_plan.messages[-3:]) + "）"
        logger.error(f"降风险通道放弃下单：{detail}")
        persist_emergency_fills([], decision_date=decision_date, audit={**audit, "outcome": f"aborted: {detail}"})
        return plan

    # 执行前先持久化。即使成交后进程退出或所有写入失败，巡检与下轮决策仍能看到待核对意图。
    intent_id = uuid4().hex
    audit["intent_id"] = intent_id
    intent = {
        "version": EMERGENCY_JOURNAL_VERSION,
        "kind": EMERGENCY_INTENT_KIND,
        "intent_id": intent_id,
        "at": datetime.now(UTC).isoformat(),
        "decision_date": decision_date,
        "audit": {**audit, "orders": [
            {"instrument": o.instrument, "amount": o.amount, "action": o.action, "reduce_only": o.reduce_only, "label": o.label}
            for o in order_plan.orders
        ]},
        "manual_review_required": True,
        "fills": [],
        "option_cashflow_btc": 0.0,
    }
    try:
        append_emergency_event(intent)
    except Exception:
        logger.critical("紧急执行意图 %s 落盘失败，未下单！请立即人工检查敞口并处置，暂停自动调度", intent_id, exc_info=True)
        raise

    fills: list[dict] = []
    outcome = "executed"
    try:
        result = rebalancer.execute_rebalance(plan.option_target, valuation_date=decision_date, plan=order_plan)
        fills = list(result.confirmed_orders)
        if not result.executed:
            outcome = "incomplete: " + "; ".join(result.messages[-3:])
    except Exception as exc:
        fills = list(order_plan.confirmed_orders)
        outcome = f"failed: {type(exc).__name__}: {exc}"
    try:
        after = _actual_positions(rebalancer, perp)
    except Exception as exc:
        after = None
        logger.warning(f"降风险通道成交后读取仓位失败: {exc}")
    persist_emergency_fills(
        fills,
        decision_date=decision_date,
        audit={**audit, "outcome": outcome, "positions_after": after},
    )
    logger.error(
        f"降风险通道结束（{outcome}），成交 {len(fills)} 笔；本地状态仍待人工核对后 --adopt-state"
    )
    return plan
