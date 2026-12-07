"""Wheel 收租引擎的生命周期结算与日权止盈（从 strategy/wheel.py 拆出）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from strategy.wheel import ShortLeg, WheelConfig, WheelState

from models.instruments import PERP_COL
from models.option_math import (
    SettlementPrices,
    coerce_date,
    expiry_date,
    is_settled,
    option_payoff_btc,
    resolve_settlement_price,
)
from models.perp import InversePerpSpec, btc_exposure_from_contracts, contracts_for_btc_exposure
from models.symbols import OptionChainSnapshot
from strategy.actions import StrategyAction, StrategyActionType
from strategy.lots import (
    OPTION_CONTRACT_SIZE_BTC,
    allocate_call_cover,
    close_lots_when_perp_flat,
    open_synthetic_lot,
    reduce_lots_on_itm_call,
)
from strategy.wheel_ops import _quote_from_snap, _remove_leg, _short_profit_pct

logger = logging.getLogger(__name__)


@dataclass
class SettlementIntents:
    """Phase 1 产出、Phase 2 消费的 perp 转移意图。

    用结算前（pre_perp）的 perp 状态决定生命周期，避免逐腿交替开/平导致的
    顺序依赖（同日周 Put + 周 Call 都 ITM 时，结果曾随 st.shorts 插入顺序而变）。
    """

    # 结算前的 perp 张数快照；Phase 2 据此分流，且与逐腿结算后的状态解耦。
    pre_perp: float
    # 周 Put ITM 且结算前无 Perp → 按实际合约数开合成敞口（可多笔 lot）每腿一条。
    put_takeovers: list[tuple[ShortLeg, float, str]] = field(default_factory=list)
    # 周 Call ITM 且结算前有 Perp → 仅关闭这些 Call 合计名义的 Perp（BTC）。
    call_close_btc: float = 0.0
    call_close_settle: float = 0.0


def _cash_settle_expired_legs(
    st: WheelState,
    date: pd.Timestamp,
    spot: float,
    ds: str,
    actions: list[StrategyAction],
    delivery: SettlementPrices = None,
) -> tuple[list[str], SettlementIntents]:
    """Phase 1：逐腿现金结算到期 short，并收集 perp 转移意图（不触碰 perp/lots）。

    精确到交割时刻（到期日 08:00 UTC）：之前 date-only 的 dte<=0 会在到期日
    08:00 之前把旧腿提前结算，还可能再开一笔同日到期腿。
    """
    logs: list[str] = []
    expired = [leg for leg in st.shorts if is_settled(leg.quote.expiration_utc, date)]
    if not expired:
        return logs, SettlementIntents(pre_perp=st.perp_contracts)

    intents = SettlementIntents(pre_perp=st.perp_contracts)
    for leg in expired:
        # 逐腿按自身到期日取交易所交割价（硬伤审查 #6）；缺失时回落 spot。
        price, exact = resolve_settlement_price(leg.quote.expiry_str, delivery, spot)
        if not exact and expiry_date(leg.quote.expiry_str) < coerce_date(date):
            # 数据缺口/周末导致晚于到期日才结算且无该到期日交割价：按运行日价近似。
            logger.warning(
                "腿 %s 到期日 %s 迟至 %s 才结算且无交割价，按当日价近似 payoff",
                leg.quote.raw_symbol, leg.quote.expiry_str, ds,
            )
        payoff = option_payoff_btc(price, leg.quote.strike, leg.option_type)
        settlement = payoff * leg.contracts
        if settlement > 0:
            st.premium.force_debit(settlement, f"到期结算 {leg.quote.raw_symbol}", ds)
        settlement_event_id = f"settle:{ds}:{leg.quote.raw_symbol}:{leg.contracts}"
        actions.append(StrategyAction(
            date=ds,
            action_type=StrategyActionType.OPTION_SETTLEMENT,
            symbol=leg.quote.raw_symbol,
            quantity_delta=leg.contracts,
            target_quantity=0.0,
            price_btc=payoff,
            cashflow_btc=-settlement,
            reason=f"到期结算 {leg.quote.raw_symbol}",
            metadata={
                "option_type": leg.option_type,
                "tenor": leg.tenor,
                "strike": leg.quote.strike,
                "settlement_event_id": settlement_event_id,
                "settlement_price": price,
                "delivery_price_exact": exact,
            },
        ))

        itm = settlement > 0
        if leg.tenor == "weekly" and leg.option_type == "P" and itm and intents.pre_perp <= 0:
            intents.put_takeovers.append((leg, settlement, settlement_event_id))
        elif leg.tenor == "weekly" and leg.option_type == "C" and itm and intents.pre_perp > 0:
            intents.call_close_btc += leg.contracts * OPTION_CONTRACT_SIZE_BTC
            intents.call_close_settle += settlement
        else:
            tag = "日权" if leg.tenor == "daily" else "周期权"
            state = "ITM" if itm else "OTM"
            logs.append(f"{tag} {leg.option_type} {leg.quote.raw_symbol} 到期 {state}，现金结算 {settlement:.4f} BTC")
        _remove_leg(st, leg)

    return logs, intents


def _close_itm_call_perp(
    st: WheelState,
    spot: float,
    spec: InversePerpSpec,
    ds: str,
    intents: SettlementIntents,
    actions: list[StrategyAction],
) -> list[str]:
    """周 Call ITM：按剩余 Call cover 守恒缩减 perp（Phase 2 call 分支）。

    ITM Call 只关闭对应比例的合成敞口；OTM Call 已在 _remove_leg 中释放 allocation。
    """
    logs: list[str] = []
    open_btc = btc_exposure_from_contracts(intents.pre_perp, spot, spec)
    # cover 守恒：平仓量须为其余未到期 short Call 保留 perp 对冲，否则残余
    # Call 在 perp 被全平后变裸卖（rally 后 perp BTC 敞口缩小，可能 < 到期
    # Call 名义，旧逻辑 close_btc=min(call, open) 会把 perp 平光）。
    remaining_call_btc = sum(
        leg.contracts * OPTION_CONTRACT_SIZE_BTC
        for leg in st.shorts
        if leg.option_type == "C" and leg.contracts > 0
    )
    close_btc = min(intents.call_close_btc, max(open_btc - remaining_call_btc, 0.0))
    if st.lots:
        close_btc = reduce_lots_on_itm_call(st.lots, close_btc)
    perp_delta = -contracts_for_btc_exposure(spot, close_btc, spec)
    st.perp_contracts = max(0.0, st.perp_contracts + perp_delta)
    if st.perp_contracts <= 1e-12:
        st.perp_contracts = 0.0
        st.basis_strike = 0.0
        # inverse perp BTC 敞口随 spot 上涨缩小；全平后 lot 可能仍有剩余 → 幽灵 cover
        close_lots_when_perp_flat(st.lots)
    actions.append(StrategyAction(
        date=ds,
        action_type=StrategyActionType.PERP_REBALANCE,
        symbol=PERP_COL,
        quantity_delta=perp_delta,
        target_quantity=st.perp_contracts,
        reason="weekly_call_itm_close_perp",
        metadata={"spot": spot, "closed_synthetic_btc": close_btc},
    ))
    logs.append(
        f"周期 Call 到期 ITM 现金结算 {intents.call_close_settle:.4f} BTC "
        f"→ 平 Perp 敞口 {close_btc:.4f} BTC"
    )
    if remaining_call_btc > 0 and close_btc < intents.call_close_btc - 1e-12:
        logs.append(
            f"为 {remaining_call_btc:.4f} BTC 未到期 short Call 保留 perp cover，"
            f"少平 {intents.call_close_btc - close_btc:.4f} BTC"
        )
    return logs


def _open_put_takeover_perp(
    st: WheelState,
    spot: float,
    spec: InversePerpSpec,
    ds: str,
    intents: SettlementIntents,
    actions: list[StrategyAction],
) -> list[str]:
    """周 Put ITM：按到期合约数开合成 perp lot（Phase 2 put 分支）。"""
    logs: list[str] = []
    total_synth = 0.0
    total_settlement = 0.0
    basis = 0.0
    for leg, settlement, event_id in intents.put_takeovers:
        synth = leg.contracts * OPTION_CONTRACT_SIZE_BTC
        perp_contracts = contracts_for_btc_exposure(spot, synth, spec)
        lot = open_synthetic_lot(
            source_put_symbol=leg.quote.raw_symbol,
            settlement_event_id=event_id,
            option_contracts=leg.contracts,
            perp_instrument=spec.symbol,
            perp_contracts=perp_contracts,
            perp_reference_price=spot,
            basis_strike_usd=leg.quote.strike,
            opened_at=leg.quote.expiration_utc,
        )
        st.lots.append(lot)
        total_synth += synth
        total_settlement += settlement
        basis = leg.quote.strike
    st.perp_contracts = contracts_for_btc_exposure(spot, total_synth, spec)
    st.basis_strike = basis
    # 审计 E4/F1：Put takeover 建 lot 前可能已有未分配的 short Call；
    # 立即按现有 Call 名义 FIFO 配平，避免 capacity 漏记孤儿 Call。
    preexisting_call_btc = sum(
        leg.contracts * OPTION_CONTRACT_SIZE_BTC
        for leg in st.shorts
        if leg.option_type == "C" and leg.contracts > 0
    )
    if preexisting_call_btc > 0:
        allocate_call_cover(st.lots, preexisting_call_btc)
    actions.append(StrategyAction(
        date=ds,
        action_type=StrategyActionType.PERP_REBALANCE,
        symbol=PERP_COL,
        quantity_delta=st.perp_contracts,
        target_quantity=st.perp_contracts,
        reason="weekly_put_itm_takeover",
        metadata={
            "basis_strike": st.basis_strike,
            "spot": spot,
            "synthetic_btc": total_synth,
            "source_put_contracts": sum(leg.contracts for leg, _, _ in intents.put_takeovers),
            "lot_ids": [lot.lot_id for lot in st.lots[-len(intents.put_takeovers):]],
        },
    ))
    logs.append(
        f"周期 Put 到期 ITM 现金结算 {total_settlement:.4f} BTC "
        f"→ 多 Perp {st.perp_contracts:.0f} 张 "
        f"(synthetic {total_synth:.4f} BTC, basis {st.basis_strike:.0f})"
    )
    return logs


def _apply_perp_transfers(
    st: WheelState,
    spot: float,
    spec: InversePerpSpec,
    ds: str,
    intents: SettlementIntents,
    actions: list[StrategyAction],
) -> list[str]:
    """Phase 2：据结算前状态一次性施加 perp 转移——call 平仓优先于 put 开仓。"""
    if intents.call_close_btc > 0 and intents.pre_perp > 0:
        return _close_itm_call_perp(st, spot, spec, ds, intents, actions)
    if intents.put_takeovers and intents.pre_perp <= 0:
        return _open_put_takeover_perp(st, spot, spec, ds, intents, actions)
    return []


def _settle_expired_legs(
    st: WheelState,
    date: pd.Timestamp,
    spot: float,
    cfg: WheelConfig,
    spec: InversePerpSpec,
    ds: str,
    actions: list[StrategyAction],
    delivery: SettlementPrices = None,
) -> list[str]:
    """到期结算入口：Phase 1 现金结算（逐腿交割价）→ Phase 2 perp 转移（spot=当日结算价）。"""
    # Put takeover 定仓不读任何固定配置（数量由到期 Put 合约数决定；perp_size_btc 已删除）。
    _ = cfg
    logs, intents = _cash_settle_expired_legs(st, date, spot, ds, actions, delivery)
    logs.extend(_apply_perp_transfers(st, spot, spec, ds, intents, actions))
    return logs


def _check_daily_take_profit(
    st: WheelState,
    snap: OptionChainSnapshot,
    cfg: WheelConfig,
    regime: str,
    ds: str,
    carcass: bool,
    actions: list[StrategyAction],
) -> list[str]:
    """日权止盈按腿上持久化的 exit policy 执行，不依赖当前 regime。"""
    logs: list[str] = []
    _ = regime  # 保留参数以兼容调用方；exit policy 已与 regime 解耦
    default_threshold = cfg.volatile_daily_take_profit_pct

    for leg in list(st.shorts):
        if leg.tenor != "daily":
            continue
        threshold = leg.take_profit_pct if leg.take_profit_pct is not None else default_threshold
        if carcass:
            threshold = min(threshold, cfg.carcass_take_profit_floor_pct)
        # 快照缺该腿时用 _refresh_short_quotes 已刷新的理论 mark，而非直接跳过——
        # 否则盈利的日权腿（合约退市 / REST 不再返回）永远无法止盈。
        cur = _quote_from_snap(snap, leg.quote.raw_symbol)
        cur_mark = cur.mark if cur is not None else leg.quote.mark
        pct = _short_profit_pct(leg, cur_mark)
        if pct >= threshold:
            cost = cur_mark * leg.contracts + (
                cfg.fees.option_trade_fee_btc(cur_mark, leg.contracts, ds) if cfg.fees else 0.0
            )
            st.premium.force_debit(cost, f"买回日权 {leg.quote.raw_symbol}", ds)
            actions.append(StrategyAction(
                date=ds,
                action_type=StrategyActionType.BUY_TO_CLOSE_OPTION,
                symbol=leg.quote.raw_symbol,
                quantity_delta=leg.contracts,
                target_quantity=0.0,
                price_btc=cur_mark,
                cashflow_btc=-cost,
                reason=f"买回日权 {leg.quote.raw_symbol}",
                metadata={
                    "profit_pct": pct,
                    "carcass": carcass,
                    "exit_policy_id": leg.exit_policy_id,
                    "take_profit_pct": threshold,
                },
            ))
            _remove_leg(st, leg)
            tag = "捡尸体止盈" if carcass else "日权止盈"
            logs.append(
                f"{tag} {pct:.0%}：买回 {leg.quote.raw_symbol} ×{leg.contracts:.0f} "
                f"(入场 {leg.quote.mark:.4f} → 现价 {cur_mark:.4f} BTC)"
            )
    return logs
