"""Step 3 子模块：尾部 wing 的结算、滚动、买卖与回滚"""

from __future__ import annotations

from dataclasses import replace

import pandas as pd

from models.option_math import SettlementPrices, is_settled, option_payoff_btc, resolve_settlement_price
from models.perp import btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from models.symbols import OptionQuote
from strategy.actions import StrategyAction, StrategyActionType
from strategy.lots import (
    OPTION_CONTRACT_SIZE_BTC,
    aggregate_short_contracts,
    short_perp_usd,
    uncovered_put_contracts,
)
from strategy.tail import PortfolioExposure, estimate_tail_cost, pick_tail_leg, should_buy_tail, should_roll_tail
from strategy.tail_engine.helpers import _expiry_dte, _tail_side_from_decision, _tail_value_btc, _unit_price_btc
from strategy.tail_engine.state import _TailContext, _TailTransition
from strategy.wheel import WheelState


def _sell_tail(
    st: WheelState,
    tail: OptionQuote,
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    opt_size: float,
    reason: str,
    metadata: dict,
) -> StrategyAction:
    old_value = _tail_value_btc(tail, snap, spot, date, opt_size)
    if old_value > 0:
        st.premium.credit(old_value, reason, ds)
    return StrategyAction(
        date=ds,
        action_type=StrategyActionType.SELL_TAIL,
        symbol=tail.raw_symbol,
        quantity_delta=-opt_size,
        target_quantity=0.0,
        price_btc=_unit_price_btc(old_value, opt_size),
        cashflow_btc=old_value,
        reason=reason,
        metadata=metadata,
    )


def _settle_expired_wings(
    context: _TailContext,
    transition: _TailTransition,
    delivery_price: SettlementPrices = None,
) -> None:
    # 结算时刻判定统一走 is_settled（审计 #8）：context.date 是裸日期（午夜），
    # 加 decision_hour_utc 后与 wheel/backtest 的 timestamp 规则一致——
    # decision_hour < 8 时不再出现「wing 已删、同到期 short 还挂着」的分叉。
    decision_ts = context.date + pd.Timedelta(hours=_decision_hour(context.raw_config))
    # 结算价优先用交易所交割价；缺省回落当日决策 spot（与 run_wheel_day 对齐，P1-11）
    for side in list(transition.wings):
        tail, qty = transition.wings[side]
        if not is_settled(tail.expiry_str, decision_ts):
            continue
        # 逐 wing 按自身到期日取交割价（硬伤审查 #6），缺省回落当日决策 spot
        settle_spot, _exact = resolve_settlement_price(tail.expiry_str, delivery_price, context.spot)
        settlement = option_payoff_btc(settle_spot, tail.strike, tail.option_type) * qty
        reason = f"尾部到期结算 {tail.raw_symbol}"
        if settlement > 0:
            # 结算现金流不是成交：带事件编号，实盘从成交重建池时保留（审计 B-12）
            context.state.premium.credit(
                settlement, reason, context.date_string,
                event_id=f"tail_settle:{context.date_string}:{tail.raw_symbol}:{qty}",
            )
        transition.actions.append(StrategyAction(
            date=context.date_string,
            action_type=StrategyActionType.TAIL_SETTLEMENT,
            symbol=tail.raw_symbol,
            quantity_delta=-qty,
            target_quantity=0.0,
            price_btc=_unit_price_btc(settlement, qty),
            cashflow_btc=settlement,
            reason=reason,
            metadata={"option_type": tail.option_type, "strike": tail.strike, "spot": settle_spot},
        ))
        transition.logs.append(f"尾部 {tail.raw_symbol} 到期现金结算 {settlement:.4f} BTC")
        del transition.wings[side]


def _wings_excluding_settled(
    snapshot: dict[str, tuple[OptionQuote, float]],
    date: pd.Timestamp,
    cfg: dict | None = None,
) -> dict[str, tuple[OptionQuote, float]]:
    """tail 拒单整盘回滚 wings 快照时，排除当日已到期（已被 _settle_expired_wings
    结算并删除）的 wing。

    结算是真实经济事件，不应被 tail 交易拒单的整盘回滚复活——否则会重复结算
    同一笔交割（审计 C2）。仅回滚未到期 wing 到交易前状态。
    判定与 _settle_expired_wings 同一规则（is_settled，审计 #8）。
    """
    decision_ts = date + pd.Timedelta(hours=_decision_hour(cfg))
    return {
        side: (quote, qty)
        for side, (quote, qty) in snapshot.items()
        if not is_settled(quote.expiry_str, decision_ts)
    }


def _decision_hour(cfg: dict | None) -> int:
    """decision_hour_utc（审计 #8 配套）：无配置时与全项目 fallback 一致取 9。"""
    if not cfg:
        return 9
    return int(cfg.get("wheel", {}).get("decision_hour_utc", 9))


def _rollback_wings_for_rejected_tail(
    wings_post: dict[str, tuple[OptionQuote, float]],
    wings_snapshot: dict[str, tuple[OptionQuote, float]],
    decisions: list,
    date: pd.Timestamp,
    cfg: dict | None = None,
) -> dict[str, tuple[OptionQuote, float]]:
    """仅回滚「有被拒 tail 动作的 side」到 manage 前（恢复旧 wing / 撤销新买，
    排除当日已结算）；异侧已批准 buy_tail 的新 wing 保留（审计 R18-1）。"""
    rejected_sides = {
        _tail_side_from_decision(d)
        for d in decisions
        if (not d.approved)
        and d.intent.metadata.get("strategy_action_type") in {"sell_tail", "buy_tail"}
    }
    rejected_sides.discard(None)
    snapshot = _wings_excluding_settled(wings_snapshot, date, cfg)
    out = dict(wings_post)
    for side in rejected_sides:
        if side in snapshot:
            out[side] = snapshot[side]   # 被拒 sell_tail：恢复旧 wing（未真卖）
        else:
            out.pop(side, None)          # 被拒 buy_tail：撤销新买（无旧 wing 可恢复）
    return out


def _roll_expiring_wing(
    context: _TailContext,
    transition: _TailTransition,
    side: str,
) -> None:
    if side not in transition.wings:
        return
    tail, qty = transition.wings[side]
    dte = _expiry_dte(tail.expiry_str, context.date)
    if dte >= context.config.rollover_dte:
        return

    target_delta = context.config.put_delta if side == "P" else context.config.call_delta
    candidate = pick_tail_leg(
        context.snapshot.quotes,
        side,
        context.config.far_dte,
        target_delta,
        max_spread_pct=context.config.max_entry_spread_pct,
    )
    if candidate is None:
        transition.logs.append(f"{side} 尾部临近到期，暂不滚动：无候选腿")
        return

    roll_cost = estimate_tail_cost(candidate) * qty
    old_value = _tail_value_btc(tail, context.snapshot, context.spot, context.date, qty)
    roll_current = replace(tail, mark_price=old_value / qty) if qty > 0 else tail
    ok, reason = should_roll_tail(
        roll_current,
        candidate,
        context.state.premium.balance_btc + old_value,
        roll_cost,
        max_spread_pct=context.config.roll_max_spread_pct,
        expensive_mult=context.config.rollover_expensive_mult,
    )
    if not ok:
        transition.logs.append(f"{side} 尾部临近到期，暂不滚动：{reason}")
        return

    transition.logs.append(f"{side} 尾部滚动通过三判断：{reason}")
    transition.actions.append(_sell_tail(
        context.state,
        tail,
        context.snapshot,
        context.spot,
        context.date,
        context.date_string,
        qty,
        f"卖旧尾部 {tail.raw_symbol}",
        {"roll_reason": reason, "candidate": candidate.raw_symbol, "side": side},
    ))
    del transition.wings[side]


def _drop_unneeded_wings(
    context: _TailContext,
    transition: _TailTransition,
    sides: tuple[str, ...],
) -> None:
    """卖出当前持有但不在所需集合内的 wing。"""
    for side in list(transition.wings):
        if side in sides:
            continue
        tail, qty = transition.wings[side]
        transition.actions.append(_sell_tail(
            context.state,
            tail,
            context.snapshot,
            context.spot,
            context.date,
            context.date_string,
            qty,
            f"切换尾部卖旧腿 {tail.raw_symbol}",
            {"new_sides": list(sides)},
        ))
        transition.logs.append(f"尾部方向切换：卖旧 {tail.raw_symbol}（不再需要 {side}）")
        del transition.wings[side]


def _wing_quantity_for_side(
    state: WheelState,
    side: str,
    fallback: float,
    spot: float,
    spec,
) -> float:
    """Wing 数量按该方向的风险名义匹配（BTC 本位）。

    - Call wing：卖出的 Call 张数 + 持有 USD 的 BTC 名义（空 perp USD / spot）——
      两者都在上涨中按 BTC 计亏损；
    - Put wing：裸 Put 张数（超出 USD 覆盖部分）+ 多头 perp 的 BTC 敞口；
    - 都为 0 时回退配置张数。
    """
    if side == "C":
        qty = aggregate_short_contracts(state.shorts, "C")
        if spot > 0:
            qty += short_perp_usd(state.perp_contracts, spec) / spot / OPTION_CONTRACT_SIZE_BTC
    else:
        qty = uncovered_put_contracts(state.shorts, state.perp_contracts, spec)
        if state.perp_contracts > 0 and spot > 0:
            qty += btc_exposure_from_contracts(state.perp_contracts, spot, spec) / OPTION_CONTRACT_SIZE_BTC
    return qty if qty > 0 else fallback


def _buy_required_tail(
    context: _TailContext,
    transition: _TailTransition,
    side: str | None,
    exposure: PortfolioExposure,
) -> None:
    if side is None:
        return
    held = transition.held_sides
    existing = transition.wings.get(side)
    buy, trigger = should_buy_tail(
        exposure,
        existing[0] if existing else None,
        context.state.premium.balance_btc,
        context.config,
        current_tail_dte=_expiry_dte(existing[0].expiry_str, context.date) if existing else None,
        for_side=side,
        held_sides=held,
    )
    if not buy:
        return

    target_delta = context.config.put_delta if side == "P" else context.config.call_delta
    candidate = pick_tail_leg(
        context.snapshot.quotes,
        side,
        context.config.far_dte,
        target_delta,
        max_spread_pct=context.config.max_entry_spread_pct,
    )
    if candidate is None:
        transition.logs.append(f"需要 {side} 尾部套保，但当前链无有效/可成交候选腿")
        return

    spec = get_perp_spec(get_perp_symbol(context.raw_config), context.raw_config)
    wing_qty = _wing_quantity_for_side(
        context.state, side, context.contracts, context.spot, spec,
    )
    if wing_qty <= 0:
        transition.logs.append(f"需要 {side} 尾部套保，但风险量为 0")
        return

    cost = estimate_tail_cost(candidate) * wing_qty
    forced = context.config.force_hedge_on_short_put and exposure.unbounded_downside and side == "P"
    budget = context.state.premium.allocate(cost, context.config.premium_pct_to_tail)
    # 正常拨款：严格受 premium_pct_to_tail 约束，不得用「余额够」绕过预算上限。
    # forced_risk_hedge 可越过预算，但不得反过来授权新开短腿。
    if not forced and budget < cost:
        transition.logs.append(f"尾部预算不足：需要 {cost:.4f} BTC，可用 {budget:.4f} BTC")
        return

    reason = f"买尾部 {side} {candidate.raw_symbol}"
    if context.state.premium.balance_btc >= cost:
        context.state.premium.debit(cost, reason, context.date_string)
    else:
        # 强制套保的透支有上限（max_negative_premium_btc）：「借钱买保护」
        # 必须有边界，否则溢价池不足时可能无限透支（设计审查 finding #2）。
        # 超过上限时按实际可成交金额缩减 wing_qty（部分套保），而非拒绝成交。
        actual_cost = context.state.premium.force_debit_capped(
            cost, reason, context.date_string,
            max_overdraft=context.config.max_negative_premium_btc,
        )
        if actual_cost <= 0:
            transition.logs.append(f"尾部预算不足且透支已达上限，拒绝成交：需要 {cost:.4f} BTC")
            return
        if actual_cost < cost:
            # 按实际扣款比例缩减张数，保持 cost/qty 比例一致
            wing_qty = wing_qty * (actual_cost / cost)
            transition.logs.append(
                f"尾部预算不足，按透支上限 {context.config.max_negative_premium_btc:.4f} BTC "
                f"缩减为 {wing_qty:.2f} 张（原 {cost:.4f} BTC → 实际 {actual_cost:.4f} BTC）"
            )
            cost = actual_cost
    transition.actions.append(StrategyAction(
        date=context.date_string,
        action_type=StrategyActionType.BUY_TAIL,
        symbol=candidate.raw_symbol,
        quantity_delta=wing_qty,
        target_quantity=wing_qty,
        price_btc=_unit_price_btc(cost, wing_qty),
        cashflow_btc=-cost,
        reason=reason,
        metadata={
            "side": side,
            "forced": forced,
            "budget_btc": budget,
            "estimated_cost_btc": cost,
            "trigger": trigger,
            "aggregate_short_contracts": aggregate_short_contracts(context.state.shorts, side),
        },
    ))
    forced_note = ", 强制套保" if forced else ""
    transition.logs.append(
        f"买远期 {side} 套保 {candidate.raw_symbol} "
        f"({cost:.4f} BTC, ×{wing_qty:.2f}, {trigger}{forced_note})"
    )
    transition.wings[side] = (candidate, wing_qty)
