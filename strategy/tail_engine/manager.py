"""Step 3 子模块：保证金门控、原子尾部决策、执行目标落账"""

from __future__ import annotations

from dataclasses import replace

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary, sync_pool_from_summary
from models.instruments import PERP_COL
from models.option_math import SettlementPrices
from models.perp import PERP_INSTRUMENT, btc_exposure_from_contracts, get_perp_spec
from models.symbols import OptionQuote
from risk.limits import RiskManager
from strategy.actions import StrategyAction, StrategyActionType
from strategy.intents import intents_from_target_positions
from strategy.lots import close_lots_when_perp_flat, reduce_lots_on_itm_call
from strategy.tail import TailConfig, choose_tail_side, normalize_tail_sides
from strategy.tail_engine.helpers import (
    _action_maps,
    _price_map_for_positions,
    _record_new_premium_events,
    _symbol_price_btc,
    _tail_side_from_decision,
)
from strategy.tail_engine.lifecycle import (
    _buy_required_tail,
    _drop_unneeded_wings,
    _roll_expiring_wing,
    _settle_expired_wings,
)
from strategy.tail_engine.paper import PaperBroker
from strategy.tail_engine.state import (
    TailDayResult,
    TargetExecutionResult,
    _exposure,
    _merge_wings,
    _primary_wing,
    _TailContext,
    _TailTransition,
)
from strategy.wheel import WheelState, _remove_leg, portfolio_margin_btc, sync_phase, wheel_positions


def _manage_tail(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    opt_size: float,
    tcfg: TailConfig,
    cfg: dict,
    delivery_price: SettlementPrices = None,
) -> TailDayResult:
    context = _TailContext(st, snap, spot, date, ds, opt_size, tcfg, cfg)
    transition = _TailTransition(wings=dict(wings))
    _settle_expired_wings(context, transition, delivery_price=delivery_price)
    for side in list(transition.wings):
        _roll_expiring_wing(context, transition, side)
    exposure = _exposure(st)
    side = choose_tail_side(exposure)
    sides = normalize_tail_sides(side)
    _drop_unneeded_wings(context, transition, sides)
    # 双边：按所需顺序分别买入缺失方向（可同时持有 Put+Call）
    for needed in sides:
        _buy_required_tail(context, transition, needed, exposure)

    if not sides:
        side_label: str | None = None
    elif len(sides) == 1:
        side_label = sides[0]
    else:
        side_label = ",".join(sides)

    return TailDayResult(
        transition.wings,
        side_label,
        transition.actions,
        transition.logs,
    )


def _apply_margin_controls(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    opt_size: float,
    wcfg,
    regime: str,
    strict: bool,
    *,
    reduce_wings: dict[str, tuple[OptionQuote, float]] | None = None,
) -> tuple[dict[str, float], list[StrategyAction], list[str], float, float, float]:
    """保证金门控。

    - new_risk / 目标仓位：用 ``wings``（含计划新买保护翼的 projected MM）。
    - force-reduce 判定：用 ``reduce_wings``（默认=wings；propose 传入 manage 前
      snapshot）——裸仓真实无翼时不得因「计划买翼」压低 MM 而漏触发（审计 E1）。
    """
    primary, primary_qty, extra = _primary_wing(wings)
    pos = wheel_positions(st)
    _merge_wings(pos, wings)
    mm_btc, mm_pct, new_risk_limit = portfolio_margin_btc(
        st, spot, primary, primary_qty, wcfg, regime,
        extra_longs=extra, limit_kind="new_risk",
    )
    held = wings if reduce_wings is None else reduce_wings
    r_primary, r_qty, r_extra = _primary_wing(held)
    _, unhedged_mm_pct, reduce_limit = portfolio_margin_btc(
        st, spot, r_primary, r_qty, wcfg, regime,
        extra_longs=r_extra, limit_kind="reduce",
    )
    actions: list[StrategyAction] = []
    logs: list[str] = []
    if strict and unhedged_mm_pct > reduce_limit:
        actions, logs, mm_btc, mm_pct, new_risk_limit = _force_reduce_margin(
            st, snap, spot, date, ds, r_primary, r_qty, wcfg, regime,
            extra_longs=r_extra,
        )
        pos = wheel_positions(st)
        _merge_wings(pos, wings)
    return pos, actions, logs, mm_btc, mm_pct, new_risk_limit



def _atomic_tail_decisions(decisions: list) -> list:
    """尾部滚动/切换必须原子：若旧腿 sell_tail 被风控拒绝，**同侧**配对 buy_tail 也不得成交。

    否则会出现「旧腿未卖 + 新腿已买」的双尾目标持仓——exec_book / positions.csv /
    实盘目标都会同时持有新旧两条尾部，而 wheel 不跟踪旧尾（仅本地变量）无法自纠，
    导致实盘按错误成本基础双倍套保。

    审计 E1：旧实现任一 sell_tail 拒 → 全部 buy_tail 拒，会错杀未配对的强制 P-wing。
    现仅拒绝与被拒 sell_tail **同 side** 的 buy_tail。
    """
    rejected_sides = {
        _tail_side_from_decision(d)
        for d in decisions
        if (not d.approved)
        and d.intent.metadata.get("strategy_action_type") == "sell_tail"
    }
    rejected_sides.discard(None)
    if not rejected_sides:
        return decisions
    return [
        replace(d, approved=False, reason="rejected_tail_roll_not_atomic")
        if (
            d.approved
            and d.intent.metadata.get("strategy_action_type") == "buy_tail"
            and _tail_side_from_decision(d) in rejected_sides
        )
        else d
        for d in decisions
    ]


def _tail_action_rejected(decisions: list) -> bool:
    """sell_tail / buy_tail 任一被拒（含原子配对拒绝）。"""
    return any(
        (not d.approved)
        and d.intent.metadata.get("strategy_action_type") in {"sell_tail", "buy_tail"}
        for d in decisions
    )


def _rollback_rejected_opens(
    st: WheelState,
    actions: list[StrategyAction],
    decisions: list,
    ds: str,
) -> None:
    """风险拒绝开仓后回滚已 mutation 的 committed strategy state。

    run_wheel_day / _manage_tail 会在风控前改写 shorts/premium/tail；若
    opening-risk 或 tail 动作被拒，必须撤销对应状态，避免「订单没下、状态已前进」。
    """
    rejected = {
        d.intent.symbol
        for d in decisions
        if (not d.approved) and (
            d.intent.is_opening_risk
            or d.intent.metadata.get("strategy_action_type") in {"sell_tail", "buy_tail"}
        )
    }
    if not rejected:
        return

    for action in reversed(actions):
        if action.symbol not in rejected:
            continue
        if action.action_type == StrategyActionType.SELL_TO_OPEN_OPTION:
            st.shorts = [leg for leg in st.shorts if leg.quote.raw_symbol != action.symbol]
            credit = float(action.cashflow_btc or 0.0)
            if credit > 0:
                st.premium.reverse_credit(
                    credit, f"风控拒绝回滚 {action.symbol}", ds,
                )
            if st.lots and action.metadata.get("option_type") == "C":
                from strategy.lots import OPTION_CONTRACT_SIZE_BTC, release_call_cover
                release_call_cover(
                    st.lots, abs(float(action.quantity_delta)) * OPTION_CONTRACT_SIZE_BTC,
                )
        elif action.action_type == StrategyActionType.SELL_TAIL:
            credit = float(action.cashflow_btc or 0.0)
            if credit > 0:
                st.premium.reverse_credit(
                    credit, f"风控拒绝回滚 sell_tail {action.symbol}", ds,
                )
        elif action.action_type == StrategyActionType.BUY_TAIL:
            cost = abs(float(action.cashflow_btc or 0.0))
            if cost > 0:
                st.premium.reverse_debit(
                    cost, f"风控拒绝回滚 buy_tail {action.symbol}", ds,
                )
    sync_phase(st)


def _execute_strategy_target(
    *,
    st: WheelState,
    pos: dict[str, float],
    actions: list[StrategyAction],
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    regime: str,
    mm_btc: float,
    mm_pct: float,
    mm_limit: float,
    premium_cursor: int,
    ledger: Ledger,
    exec_book: PositionBook,
    risk: RiskManager,
    paper: PaperBroker,
) -> TargetExecutionResult:
    # 先审批与回滚，再冻结 premium cursor/summary，避免被拒权利金进入当日 journal（A9）。
    for action in actions:
        ledger.record(action.to_event())
    reason_by_symbol, metadata_by_symbol = _action_maps(actions)
    prices = _price_map_for_positions({**exec_book.to_dict(), **pos}, snap, spot, date)
    intents = intents_from_target_positions(
        date=ds,
        current_positions=exec_book.to_dict(),
        target_positions=pos,
        price_map=prices,
        reason="step3_target_rebalance",
        reason_by_symbol=reason_by_symbol,
        metadata_by_symbol=metadata_by_symbol,
    )
    for intent in intents:
        ledger.record(intent.to_event())
    decisions = risk.approve(
        intents,
        mm_btc=mm_btc,
        mm_pct=mm_pct,
        mm_limit_pct=mm_limit,
        metadata={"regime": regime, "phase": st.phase.value},
    )
    decisions = _atomic_tail_decisions(decisions)
    _rollback_rejected_opens(st, actions, decisions, ds)
    premium_cursor = _record_new_premium_events(ledger, st.premium.ledger, premium_cursor)
    premium_summary = PremiumSummary.from_ledger(ledger)
    sync_pool_from_summary(st.premium, premium_summary)
    for decision in decisions:
        ledger.record(decision.to_event())
    paper.execute(decisions, book=exec_book, ledger=ledger, cash_accounting=False)
    return TargetExecutionResult(
        premium_cursor=premium_cursor,
        premium_summary=premium_summary,
        intents=intents,
        decisions=decisions,
        executed_positions=exec_book.to_dict(),
    )


def _force_reduce_margin(
    st: WheelState,
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    tail: OptionQuote | None,
    opt_size: float,
    wcfg,
    regime: str,
    *,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
) -> tuple[list[StrategyAction], list[str], float, float, float]:
    actions: list[StrategyAction] = []
    logs: list[str] = []
    # 强平阈值用 reduce_mm_pct_for（emergency_reduce_limit），开仓门控仍用 new_risk。
    mm_btc, mm_pct, mm_limit = portfolio_margin_btc(
        st, spot, tail, opt_size if tail else 0.0, wcfg, regime,
        extra_longs=extra_longs, limit_kind="reduce",
    )
    while mm_pct > mm_limit and st.shorts:
        leg = max(
            st.shorts,
            key=lambda s: (
                1 if s.tenor == "daily" else 0,
                _symbol_price_btc(s.quote.raw_symbol, snap, spot, date) * s.contracts,
            ),
        )
        price = _symbol_price_btc(leg.quote.raw_symbol, snap, spot, date)
        cost = price * leg.contracts
        reason = f"MM 超限强制买回 {leg.quote.raw_symbol}"
        st.premium.force_debit(cost, reason, ds)
        # 与 _trim_wind_legs / take-profit / rollback 对称：关 Call 必须释放 lot allocation
        _remove_leg(st, leg)
        actions.append(StrategyAction(
            date=ds,
            action_type=StrategyActionType.BUY_TO_CLOSE_OPTION,
            symbol=leg.quote.raw_symbol,
            quantity_delta=leg.contracts,
            target_quantity=0.0,
            price_btc=price,
            cashflow_btc=-cost,
            reason=reason,
            metadata={
                "risk_control": "force_reduce_margin",
                "mm_pct_before": mm_pct,
                "mm_limit_pct": mm_limit,
                "option_type": leg.option_type,
                "tenor": leg.tenor,
            },
        ))
        logs.append(f"{reason}，MM {mm_pct:.1%} > {mm_limit:.0%}")
        sync_phase(st)
        mm_btc, mm_pct, mm_limit = portfolio_margin_btc(
            st, spot, tail, opt_size if tail else 0.0, wcfg, regime,
            extra_longs=extra_longs, limit_kind="reduce",
        )
    if mm_pct > mm_limit and st.perp_contracts > 0:
        perp_actions, perp_logs = _force_reduce_perp(
            st, spot, ds, tail, opt_size if tail else 0.0, wcfg, regime,
            extra_longs=extra_longs, mm_pct=mm_pct, mm_limit=mm_limit,
        )
        actions.extend(perp_actions)
        logs.extend(perp_logs)
    # 返回给 RiskManager 的仍是 new_risk 上限
    mm_btc, mm_pct, new_risk_limit = portfolio_margin_btc(
        st, spot, tail, opt_size if tail else 0.0, wcfg, regime,
        extra_longs=extra_longs, limit_kind="new_risk",
    )
    return actions, logs, mm_btc, mm_pct, new_risk_limit


def _force_reduce_perp(
    st: WheelState,
    spot: float,
    ds: str,
    tail: OptionQuote | None,
    tail_contracts: float,
    wcfg,
    regime: str,
    *,
    extra_longs: list[tuple[OptionQuote, float]] | None,
    mm_pct: float,
    mm_limit: float,
) -> tuple[list[StrategyAction], list[str]]:
    """短腿已全部买回、压力损失仍超紧急线 → 缩减多头 perp 至恰好不超线（止损）。

    硬伤审查 #2 的默认运行点端到端测试发现：Put 被行权转成多头 perp 后，尾部翼
    到期且溢价池为负无法滚动，裸 perp 在续跌中压力损失升到 ~100% 权益——而旧
    force-reduce 只会买回短期权，对 perp-only 组合什么都不做，emergency_reduce_limit
    形同虚设。现按二分找「保留张数上限」，只平超出部分；lot 合成敞口同步按 BTC
    名义缩减（复用 ITM Call 平 perp 的 lot 口径），全平时关闭所有 lot。
    """
    spec = wcfg.perp_spec or get_perp_spec(PERP_INSTRUMENT)
    original = st.perp_contracts

    def stress_pct(contracts: float) -> float:
        st.perp_contracts = contracts
        try:
            _, pct, _ = portfolio_margin_btc(
                st, spot, tail, tail_contracts, wcfg, regime,
                extra_longs=extra_longs, limit_kind="reduce",
            )
        finally:
            st.perp_contracts = original
        return pct

    if stress_pct(0.0) > mm_limit:
        kept = 0.0
    else:
        lo, hi = 0.0, original
        for _ in range(60):
            mid = (lo + hi) / 2
            if stress_pct(mid) <= mm_limit:
                lo = mid
            else:
                hi = mid
        kept = lo
    cut = original - kept
    if cut <= 1e-9:
        return [], []
    cut_btc = btc_exposure_from_contracts(cut, spot, spec)
    if st.lots:
        reduce_lots_on_itm_call(st.lots, cut_btc)
    st.perp_contracts = kept
    if st.perp_contracts <= 1e-9:
        st.perp_contracts = 0.0
        st.basis_strike = 0.0
        close_lots_when_perp_flat(st.lots)
    sync_phase(st)
    reason = "压力损失超紧急线强制缩减 perp"
    action = StrategyAction(
        date=ds,
        action_type=StrategyActionType.PERP_REBALANCE,
        symbol=PERP_COL,
        quantity_delta=-cut,
        target_quantity=st.perp_contracts,
        reason=reason,
        metadata={
            "risk_control": "force_reduce_margin",
            "mm_pct_before": mm_pct,
            "mm_limit_pct": mm_limit,
            "spot": spot,
            "closed_synthetic_btc": cut_btc,
        },
    )
    return [action], [f"{reason} {cut:.0f} 张（≈{cut_btc:.4f} BTC），压力 {mm_pct:.1%} > {mm_limit:.0%}"]
