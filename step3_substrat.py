"""
Step 3 — Wheel 收租 + 溢价池 + 远期尾部套保
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary, premium_events_from_pool_entries, sync_pool_from_summary
from common import (
    CACHE_PATH,
    FACTOR_PATH,
    STRATEGY_LEDGER_PATH,
    WEIGHTS_PATH,
    WHEEL_JOURNAL_PATH,
    ensure_output_dirs,
    load_config,
    log_setup,
)
from execution.paper import PaperBroker
from models.option_math import (
    black_scholes_delta,
    is_after_expiry,
    option_payoff_btc,
    theoretical_mark_btc,
    years_to_expiry,
)
from models.perp import btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from step1_data import load_cache
from step2_factor import build_factor_frame, run_step2
from strategy.actions import StrategyAction, StrategyActionType
from strategy.intents import intents_from_target_positions
from strategy.lots import OPTION_CONTRACT_SIZE_BTC, aggregate_short_contracts
from strategy.rollover import should_roll_tail
from strategy.tail import (
    PortfolioExposure,
    TailConfig,
    choose_tail_side,
    estimate_tail_cost,
    normalize_tail_sides,
    pick_tail_leg,
    should_buy_tail,
)
from strategy.wheel import (
    PERP_COL,
    WheelState,
    _remove_leg,
    portfolio_margin_btc,
    run_wheel_day,
    sync_phase,
    wheel_config_from_dict,
    wheel_positions,
)

logger = logging.getLogger(__name__)


def _tail_config(cfg: dict) -> TailConfig:
    t = cfg.get("tail", {})
    return TailConfig(
        enabled=t.get("enabled", True),
        put_delta=t.get("put_delta", 0.12),
        call_delta=t.get("call_delta", 0.12),
        far_dte=t.get("far_dte", 60),
        rollover_dte=t.get("rollover_dte", 14),
        min_premium_btc=t.get("min_premium_btc", 0.005),
        premium_pct_to_tail=t.get("premium_pct_to_tail", 0.50),
        force_hedge_on_short_put=t.get("force_hedge_on_short_put", True),
        max_entry_spread_pct=t.get("max_entry_spread_pct", 0.20),
        roll_max_spread_pct=t.get("roll_max_spread_pct", 0.12),
        rollover_expensive_mult=t.get("rollover_expensive_mult", 2.5),
    )


def _expiry_dte(expiry_str: str, date: pd.Timestamp) -> int:
    exp = datetime.strptime(expiry_str, "%Y%m%d").date()
    return max((exp - date.date()).days, 0)


def _quote_from_snap(snap, symbol: str) -> OptionQuote | None:
    for q in snap.quotes:
        if q.raw_symbol == symbol:
            return q
    return None


def _refresh_option_quote(
    quote: OptionQuote,
    snap,
    spot: float,
    date: pd.Timestamp,
) -> OptionQuote:
    current = _quote_from_snap(snap, quote.raw_symbol)
    if current is not None:
        return current
    iv = quote.mark_iv or 0.50
    return replace(
        quote,
        mark_price=theoretical_mark_btc(quote.raw_symbol, spot, date, iv),
        delta=black_scholes_delta(
            spot,
            quote.strike,
            years_to_expiry(quote.expiry_str, date),
            iv,
            quote.option_type,
        ),
        index_price=spot,
        timestamp=snap.timestamp,
    )


def _tail_value_btc(tail: OptionQuote, snap, spot: float, date: pd.Timestamp, contracts: float) -> float:
    cur = _quote_from_snap(snap, tail.raw_symbol)
    if cur:
        return cur.mark * contracts
    if is_after_expiry(tail.expiry_str, date):
        return 0.0
    if _expiry_dte(tail.expiry_str, date) == 0:
        return option_payoff_btc(spot, tail.strike, tail.option_type) * contracts
    iv = tail.mark_iv or 0.50
    return theoretical_mark_btc(tail.raw_symbol, spot, date, iv) * contracts


def _symbol_price_btc(symbol: str, snap, spot: float, date: pd.Timestamp) -> float:
    if symbol == PERP_COL:
        return 0.0
    cur = _quote_from_snap(snap, symbol)
    if cur:
        return cur.mark
    return theoretical_mark_btc(symbol, spot, date, 0.50)


def _price_map_for_positions(pos: dict[str, float], snap, spot: float, date: pd.Timestamp) -> dict[str, float]:
    return {sym: _symbol_price_btc(sym, snap, spot, date) for sym in pos}


def _record_new_premium_events(ledger: Ledger, pool_entries: list[dict], start: int) -> int:
    new_entries = pool_entries[start:]
    for event in premium_events_from_pool_entries(new_entries):
        ledger.record(event)
    return len(pool_entries)


def _unit_price_btc(total_value_btc: float, contracts: float) -> float:
    return abs(total_value_btc) / contracts if contracts > 0 else 0.0


def _action_maps(actions: list[StrategyAction]) -> tuple[dict[str, str], dict[str, dict]]:
    grouped: dict[str, list[StrategyAction]] = {}
    for action in actions:
        grouped.setdefault(action.symbol, []).append(action)

    reason_by_symbol: dict[str, str] = {}
    metadata_by_symbol: dict[str, dict] = {}
    for symbol, symbol_actions in grouped.items():
        last = symbol_actions[-1]
        metadata = last.intent_metadata()
        if len(symbol_actions) > 1:
            metadata["strategy_action_count"] = len(symbol_actions)
            metadata["strategy_action_types"] = [
                action.action_type.value
                if isinstance(action.action_type, StrategyActionType)
                else str(action.action_type)
                for action in symbol_actions
            ]
        reason_by_symbol[symbol] = last.intent_reason()
        metadata_by_symbol[symbol] = metadata
    return reason_by_symbol, metadata_by_symbol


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
    # 返回给 RiskManager 的仍是 new_risk 上限
    mm_btc, mm_pct, new_risk_limit = portfolio_margin_btc(
        st, spot, tail, opt_size if tail else 0.0, wcfg, regime,
        extra_longs=extra_longs, limit_kind="new_risk",
    )
    return actions, logs, mm_btc, mm_pct, new_risk_limit


def _exposure(st: WheelState) -> PortfolioExposure:
    return PortfolioExposure(
        has_short_put=any(s.option_type == "P" for s in st.shorts),
        has_short_call=any(s.option_type == "C" for s in st.shorts),
        has_long_perp=st.perp_contracts > 0,
        perp_contracts=st.perp_contracts,
    )


def _merge_tail(pos: dict[str, float], tail: OptionQuote | None, size: float) -> None:
    if tail:
        pos[tail.raw_symbol] = pos.get(tail.raw_symbol, 0) + size


def _merge_wings(pos: dict[str, float], wings: dict[str, tuple[OptionQuote, float]]) -> None:
    for quote, size in wings.values():
        if quote is not None and size > 0:
            pos[quote.raw_symbol] = pos.get(quote.raw_symbol, 0) + size


def _primary_wing(
    wings: dict[str, tuple[OptionQuote, float]],
) -> tuple[OptionQuote | None, float, list[tuple[OptionQuote, float]]]:
    """Put wing 作主尾部（压卖 Put MM）；Call wing 进 extra_longs。"""
    put = wings.get("P")
    call = wings.get("C")
    extra: list[tuple[OptionQuote, float]] = []
    if call is not None:
        extra.append(call)
    if put is not None:
        return put[0], put[1], extra
    if call is not None:
        return call[0], call[1], []
    return None, 0.0, []


@dataclass
class TailDayResult:
    wings: dict[str, tuple[OptionQuote, float]]
    side: str | None
    actions: list[StrategyAction]
    logs: list[str]

    @property
    def tail(self) -> OptionQuote | None:
        primary, _, _ = _primary_wing(self.wings)
        return primary

    @property
    def contracts(self) -> float:
        _, qty, _ = _primary_wing(self.wings)
        return qty


@dataclass
class TargetExecutionResult:
    premium_cursor: int
    premium_summary: PremiumSummary
    intents: list
    decisions: list
    executed_positions: dict[str, float]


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


@dataclass
class _TailContext:
    state: WheelState
    snapshot: OptionChainSnapshot
    spot: float
    date: pd.Timestamp
    date_string: str
    contracts: float
    config: TailConfig
    raw_config: dict


@dataclass
class _TailTransition:
    wings: dict[str, tuple[OptionQuote, float]] = field(default_factory=dict)
    actions: list[StrategyAction] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)

    @property
    def held_sides(self) -> tuple[str, ...]:
        return tuple(self.wings.keys())


def _settle_expired_wings(
    context: _TailContext,
    transition: _TailTransition,
    delivery_price: float | None = None,
) -> None:
    # 结算价优先用交易所交割价；缺省回落当日决策 spot（与 run_wheel_day 对齐，P1-11）
    settle_spot = (
        float(delivery_price)
        if delivery_price is not None and delivery_price > 0
        else context.spot
    )
    for side in list(transition.wings):
        tail, qty = transition.wings[side]
        if _expiry_dte(tail.expiry_str, context.date) != 0:
            continue
        settlement = option_payoff_btc(settle_spot, tail.strike, tail.option_type) * qty
        reason = f"尾部到期结算 {tail.raw_symbol}"
        if settlement > 0:
            context.state.premium.credit(settlement, reason, context.date_string)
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
) -> dict[str, tuple[OptionQuote, float]]:
    """tail 拒单整盘回滚 wings 快照时，排除当日已到期（已被 _settle_expired_wings
    结算并删除）的 wing。

    结算是真实经济事件，不应被 tail 交易拒单的整盘回滚复活——否则次日 _expiry_dte
    恒为 0 会把同一笔交割重复结算（审计 C2）。仅回滚未到期 wing 到交易前状态。
    """
    return {
        side: (quote, qty)
        for side, (quote, qty) in snapshot.items()
        if _expiry_dte(quote.expiry_str, date) != 0
    }


def _rollback_wings_for_rejected_tail(
    wings_post: dict[str, tuple[OptionQuote, float]],
    wings_snapshot: dict[str, tuple[OptionQuote, float]],
    decisions: list,
    date: pd.Timestamp,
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
    snapshot = _wings_excluding_settled(wings_snapshot, date)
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
    """Wing 数量按同向聚合短腿匹配；无同向短腿但持 Perp 多头时，P wing 按实际
    perp BTC 敞口匹配（敞口可远大于 contracts_per_leg，固定回退会欠套保）；
    其余情况回退到配置张数。"""
    qty = aggregate_short_contracts(state.shorts, side)
    if qty > 0:
        return qty
    if side == "P" and state.perp_contracts > 0 and spot > 0:
        perp_btc = btc_exposure_from_contracts(state.perp_contracts, spot, spec)
        if perp_btc > 0:
            return perp_btc / OPTION_CONTRACT_SIZE_BTC
    return fallback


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
        context.date_string,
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
    forced = context.config.force_hedge_on_short_put and exposure.has_short_put and side == "P"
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
        context.state.premium.force_debit(cost, reason, context.date_string)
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
    delivery_price: float | None = None,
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


def _tail_side_from_decision(decision) -> str | None:
    """从 intent metadata / symbol 推断 P/C 侧（审计 E1）。"""
    side = decision.intent.metadata.get("side")
    if side in {"P", "C"}:
        return side
    option_type = decision.intent.metadata.get("option_type")
    if option_type in {"P", "C"}:
        return option_type
    symbol = str(decision.intent.symbol or "")
    if symbol.endswith("-P"):
        return "P"
    if symbol.endswith("-C"):
        return "C"
    return None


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


def _series_value(series: pd.Series, date: pd.Timestamp, default):
    if date not in series.index:
        return default
    value = series.loc[date]
    return default if pd.isna(value) else value


def _restamp_snapshot(snap: OptionChainSnapshot, decision_ts: datetime) -> OptionChainSnapshot:
    """缺当日快照回退时，用决策时刻重打 quotes.timestamp，避免 DTE/hours 错算（A4）。"""
    quotes = [replace(q, timestamp=decision_ts) for q in snap.quotes]
    return OptionChainSnapshot(
        exchange=snap.exchange,
        underlying=snap.underlying,
        timestamp=decision_ts,
        quotes=quotes,
        raw=getattr(snap, "raw", None),
    )


def _journal_record(
    *,
    ds: str,
    st: WheelState,
    spot: float,
    iv: float,
    atm_iv: float | None,
    regime: str,
    equity_btc: float,
    mm_btc: float,
    mm_pct: float,
    mm_limit: float,
    premium_summary: PremiumSummary,
    actions: list[StrategyAction],
    intents: list,
    decisions: list,
    side: str | None,
    wings: dict[str, tuple[OptionQuote, float]],
    date: pd.Timestamp,
    wheel_logs: list[str],
    tail_logs: list[str],
    positions: dict[str, float],
) -> dict:
    primary, _, _ = _primary_wing(wings)
    return {
        "date": ds,
        "phase": st.phase.value,
        "spot": spot,
        "iv_rank": iv,
        "atm_iv": atm_iv,
        "regime": regime,
        "equity_btc": equity_btc,
        "maintenance_margin_btc": round(mm_btc, 6),
        "mm_pct": round(mm_pct, 4),
        "mm_limit_pct": mm_limit,
        "premium_pool": round(premium_summary.balance_btc, 6),
        "premium_earned": round(premium_summary.total_earned_btc, 6),
        "premium_spent": round(premium_summary.total_spent_btc, 6),
        "strategy_action_count": len(actions),
        "intent_count": len(intents),
        "fill_count": sum(decision.approved for decision in decisions),
        "rejected_count": sum(not decision.approved for decision in decisions),
        "tail_side": side,
        "tail_symbol": primary.raw_symbol if primary else None,
        "tail_symbols": {
            side_key: quote.raw_symbol for side_key, (quote, _) in wings.items()
        },
        "tail_dte": _expiry_dte(primary.expiry_str, date) if primary else None,
        "wheel_actions": wheel_logs,
        "tail_actions": tail_logs,
        "positions": dict(positions),
    }


@dataclass
class ProposeLiveDayResult:
    state: WheelState
    wings: dict[str, tuple[OptionQuote, float]]
    target_positions: dict[str, float]
    phase: str
    regime: str
    journal_row: dict
    premium_cursor: int


def propose_live_day(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    *,
    snap: OptionChainSnapshot,
    spot: float,
    iv_rank: float,
    atm_iv: float | None,
    regime: str,
    cfg: dict,
    date: pd.Timestamp,
    price_history: pd.Series | None = None,
    exec_book: PositionBook | None = None,
    ledger: Ledger | None = None,
    paper: PaperBroker | None = None,
    risk: RiskManager | None = None,
    premium_cursor: int = 0,
    delivery_price: float | None = None,
) -> ProposeLiveDayResult:
    """从 committed WheelState 推进单日目标（P0-5 实盘路径）。"""
    wcfg = wheel_config_from_dict(cfg)
    tcfg = _tail_config(cfg)
    opt_size = wcfg.margin.contracts_per_leg if wcfg.margin else 1.0
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", 9))
    ds = str(pd.Timestamp(date).date())
    exec_book = exec_book if exec_book is not None else PositionBook()
    ledger = ledger if ledger is not None else Ledger(initial_equity_btc=0.0)
    paper = paper if paper is not None else PaperBroker()
    risk = risk if risk is not None else RiskManager(strict=cfg.get("risk", {}).get("strict", True))

    refreshed: dict[str, tuple[OptionQuote, float]] = {}
    for side_key, (quote, qty) in wings.items():
        refreshed[side_key] = (_refresh_option_quote(quote, snap, spot, date), qty)
    wings = refreshed

    primary, primary_qty, _ = _primary_wing(wings)
    st, pos, wlogs, wactions = run_wheel_day(
        st,
        pd.Timestamp(date).normalize() + pd.Timedelta(hours=decision_hour_utc),
        snap,
        spot,
        iv_rank,
        wcfg,
        regime=regime,
        tail=primary,
        tail_contracts=primary_qty,
        price_history=price_history,
        atm_iv=atm_iv,
        return_actions=True,
        delivery_price=delivery_price,
    )
    structured_actions = list(wactions)
    tlogs: list[str] = []

    wings_snapshot = {k: (q, c) for k, (q, c) in wings.items()}
    tail_result = _manage_tail(
        st, wings, snap, spot, date, ds, opt_size, tcfg, cfg,
        delivery_price=delivery_price,
    )
    wings = tail_result.wings
    side = tail_result.side
    structured_actions.extend(tail_result.actions)
    tlogs.extend(tail_result.logs)

    pos, reduce_actions, reduce_logs, mm_btc, mm_pct, mm_limit = _apply_margin_controls(
        st,
        wings,
        snap,
        spot,
        date,
        ds,
        opt_size,
        wcfg,
        regime,
        cfg.get("risk", {}).get("strict", True),
        # E1：强平门控用 manage 前已持翼；新开仓门控仍用含计划翼的 projected wings
        reduce_wings=wings_snapshot,
    )
    structured_actions.extend(reduce_actions)
    tlogs.extend(reduce_logs)

    execution = _execute_strategy_target(
        st=st,
        pos=pos,
        actions=structured_actions,
        snap=snap,
        spot=spot,
        date=date,
        ds=ds,
        regime=regime,
        mm_btc=mm_btc,
        mm_pct=mm_pct,
        mm_limit=mm_limit,
        premium_cursor=premium_cursor,
        ledger=ledger,
        exec_book=exec_book,
        risk=risk,
        paper=paper,
    )
    if _tail_action_rejected(execution.decisions):
        # 按 side 精细回滚：异侧已批准 buy_tail 保留；当日已结算 wing 不复活（R18-1/C2）
        wings = _rollback_wings_for_rejected_tail(
            tail_result.wings, wings_snapshot, execution.decisions, date,
        )

    equity_btc = wcfg.margin.equity_btc if wcfg.margin else 1.0
    journal_row = _journal_record(
        ds=ds,
        st=st,
        spot=spot,
        iv=iv_rank,
        atm_iv=atm_iv,
        regime=regime,
        equity_btc=equity_btc,
        mm_btc=mm_btc,
        mm_pct=mm_pct,
        mm_limit=mm_limit,
        premium_summary=execution.premium_summary,
        actions=structured_actions,
        intents=execution.intents,
        decisions=execution.decisions,
        side=side,
        wings=wings,
        date=date,
        wheel_logs=wlogs,
        tail_logs=tlogs,
        positions=execution.executed_positions,
    )
    return ProposeLiveDayResult(
        state=st,
        wings=wings,
        target_positions=dict(execution.executed_positions),
        phase=st.phase.value,
        regime=regime,
        journal_row=journal_row,
        premium_cursor=execution.premium_cursor,
    )


def seed_exec_book_from_strategy(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
) -> PositionBook:
    """用 committed 仓位播种纸面账本，使单日 propose 只对增量意图做风控。"""
    book = PositionBook()
    pos = wheel_positions(st)
    _merge_wings(pos, wings)
    for symbol, qty in pos.items():
        book.set(symbol, qty)
    return book


def simulate_wheel_with_tail(
    snapshots: list,
    underlying_close: pd.DataFrame,
    iv_rank: pd.Series,
    iv_series: pd.Series,
    regime_series: pd.Series,
    cfg: dict,
    *,
    return_ledger: bool = False,
    return_state: bool = False,
    delivery_prices: pd.Series | None = None,
):
    col = underlying_close.columns[0]
    # 日频决策时刻：Deribit 08:00 UTC 交割之后（默认 09:00），到期腿在决策时
    # 已由交易所完成现金交割；早于 08:00 的决策时刻会把当日到期腿误判为未到期。
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", 9))

    snap_by_date = {pd.Timestamp(s.timestamp).tz_localize(None).normalize(): s for s in snapshots}
    st = WheelState()
    wings: dict[str, tuple[OptionQuote, float]] = {}
    all_cols: set[str] = set()
    rows: list[dict] = []
    journal: list[dict] = []
    strategy_ledger = Ledger(initial_equity_btc=0.0)
    exec_book = PositionBook()
    paper = PaperBroker()
    risk = RiskManager(strict=cfg.get("risk", {}).get("strict", True))
    premium_cursor = 0

    for i, date in enumerate(underlying_close.index):
        snap = snap_by_date.get(date)
        decision_ts = datetime(
            date.year, date.month, date.day, decision_hour_utc, 0, 0, tzinfo=UTC,
        )
        if snap is None:
            # 缺当日快照：用最近的「已发生」快照（as-of），不用 snapshots[-1]
            # （后者可能是未来快照，引入前视偏差）；若无任何已发生快照则跳过——
            # 数据起点前没有任何已发生信息，用首张（未来）快照等于前视（P2-24）。
            prior = [
                s for s in snapshots
                if pd.Timestamp(s.timestamp).tz_localize(None).normalize() <= date
            ]
            if not prior:
                continue
            snap = _restamp_snapshot(prior[-1], decision_ts)
        spot = float(underlying_close.loc[date, col])
        iv = float(_series_value(iv_rank, date, 0.0))
        atm_value = _series_value(iv_series, date, None)
        atm_iv = float(atm_value) if atm_value is not None else None
        regime = str(_series_value(regime_series, date, "normal"))
        price_hist = underlying_close[col].iloc[: i + 1]

        day_delivery: float | None = None
        if delivery_prices is not None and date in delivery_prices.index:
            day_delivery = float(delivery_prices.loc[date])

        day = propose_live_day(
            st,
            wings,
            snap=snap,
            spot=spot,
            iv_rank=iv,
            atm_iv=atm_iv,
            regime=regime,
            cfg=cfg,
            date=date,
            price_history=price_hist,
            exec_book=exec_book,
            ledger=strategy_ledger,
            paper=paper,
            risk=risk,
            premium_cursor=premium_cursor,
            delivery_price=day_delivery,
        )
        st = day.state
        wings = day.wings
        premium_cursor = day.premium_cursor
        executed_pos = day.target_positions
        all_cols.update(executed_pos)
        rows.append(executed_pos)
        journal.append(day.journal_row)

    columns = sorted(all_cols)
    data = [[row.get(c, 0.0) for c in columns] for row in rows]
    positions = pd.DataFrame(data, index=underlying_close.index, columns=columns)
    if return_state and return_ledger:
        return positions, journal, strategy_ledger, st, wings
    if return_state:
        return positions, journal, st, wings
    if return_ledger:
        return positions, journal, strategy_ledger
    return positions, journal


def latest_target_positions(positions: pd.DataFrame) -> pd.Series:
    return positions.iloc[-1][positions.iloc[-1] != 0].sort_values()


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


if __name__ == "__main__":
    log_setup()
    run_step3()
