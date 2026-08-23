"""
Wheel 收租引擎

远期稳负债 + 短端刷现金流；集成笔记优先级功能（MM/IV档位/趋势/波动属性/捡尸体/下跌分批）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from enum import Enum

import pandas as pd

from models.instruments import PERP_COL
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    mm_utilization,
    size_short_leg,
)
from models.option_math import (
    black_scholes_delta,
    coerce_date,
    expiry_date,
    option_payoff_btc,
    settlement_due,
    theoretical_mark_btc,
    years_to_expiry,
)
from models.perp import (
    PERP_INSTRUMENT,
    InversePerpSpec,
    btc_exposure_from_contracts,
    contracts_for_btc_exposure,
    get_perp_spec,
    get_perp_symbol,
)
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyAction, StrategyActionType
from strategy.calendar import pick_sell_leg, pick_sell_leg_at_dte
from strategy.carcass import carcass_min_premium, detect_carcass
from strategy.drawdown_puts import drawdown_pct, drawdown_put_targets
from strategy.iv_sizing import iv_contract_multiplier
from strategy.lots import (
    OPTION_CONTRACT_SIZE_BTC,
    SyntheticExposureLot,
    allocate_call_cover,
    call_cover_capacity_btc,
    close_lots_when_perp_flat,
    open_synthetic_lot,
    reduce_lots_on_itm_call,
    release_call_cover,
)
from strategy.premium import PremiumPool
from strategy.trend import detect_trend
from strategy.vol_attribute import prefer_tenor, vol_tenor_bias

logger = logging.getLogger(__name__)


class WheelPhase(str, Enum):
    CASH = "cash"
    SHORT_PUT = "short_put"
    LONG_PERP = "long_perp"
    SHORT_CALL = "short_call"


@dataclass
class ShortLeg:
    quote: OptionQuote
    entry_mark: float
    tenor: str
    option_type: str
    contracts: float = 1.0
    # 开仓时写入的退出策略；之后不随当前 regime 失效。
    exit_policy_id: str = "default"
    take_profit_pct: float | None = None


@dataclass
class WheelState:
    phase: WheelPhase = WheelPhase.CASH
    shorts: list[ShortLeg] = field(default_factory=list)
    perp_contracts: float = 0.0
    basis_strike: float = 0.0
    premium: PremiumPool = field(default_factory=PremiumPool)
    # Put 结算产生的合成敞口批次；Call 必须分配到具体 lot，合计不得超过剩余量。
    lots: list[SyntheticExposureLot] = field(default_factory=list)


@dataclass
class WheelConfig:
    put_delta: float = 0.25
    call_delta: float = 0.25
    perp_size_btc: float = 1.0
    iv_rank_min: float = 0.30
    perp_spec: InversePerpSpec | None = None
    sell_mode: str = "premium"
    min_sell_premium_btc: float = 0.01
    max_sell_delta: float = 0.35
    weekly_dte: int = 7
    daily_max_dte: int = 3
    volatile_daily_take_profit_pct: float = 0.80
    carcass_iv_min_pct: float = 100.0
    carcass_spread_min_pct: float = 0.08
    carcass_max_iv_mult: float = 3.0
    carcass_take_profit_floor_pct: float = 0.65
    drawdown_size_multiplier: float = 0.8
    trend_lookback: int = 10
    min_hours_to_expiry: float = 0.0
    max_entry_spread_pct: float | None = None  # None=不过滤；配置/yaml 可设 0.15
    margin: MarginConfig | None = None


def _quote_from_snap(snap: OptionChainSnapshot, symbol: str) -> OptionQuote | None:
    for q in snap.quotes:
        if q.raw_symbol == symbol:
            return q
    return None


def _refresh_short_quotes(
    st: WheelState,
    snap: OptionChainSnapshot,
    spot: float,
    date: pd.Timestamp,
) -> None:
    """Revalue open legs with the current snapshot or a theoretical fallback."""
    for leg in st.shorts:
        current = _quote_from_snap(snap, leg.quote.raw_symbol)
        if current is not None:
            leg.quote = current
            continue
        iv = leg.quote.mark_iv or 0.50
        mark = theoretical_mark_btc(leg.quote.raw_symbol, spot, date, iv)
        delta = black_scholes_delta(
            spot,
            leg.quote.strike,
            years_to_expiry(leg.quote.expiry_str, date),
            iv,
            leg.option_type,
        )
        leg.quote = replace(
            leg.quote,
            mark_price=mark,
            delta=delta,
            index_price=spot,
            timestamp=snap.timestamp,
        )


def _short_refs(st: WheelState) -> list[ShortLegRef]:
    return [ShortLegRef(quote=leg.quote, contracts=leg.contracts) for leg in st.shorts]


def _weekly_leg(st: WheelState, option_type: str) -> ShortLeg | None:
    for leg in st.shorts:
        if leg.tenor == "weekly" and leg.option_type == option_type:
            return leg
    return None


def _has_leg(st: WheelState, option_type: str, tenor: str) -> bool:
    return any(s.option_type == option_type and s.tenor == tenor for s in st.shorts)


def sync_phase(st: WheelState) -> None:
    if st.perp_contracts > 0:
        st.phase = WheelPhase.SHORT_CALL if _weekly_leg(st, "C") else WheelPhase.LONG_PERP
    elif _weekly_leg(st, "P"):
        st.phase = WheelPhase.SHORT_PUT
    else:
        st.phase = WheelPhase.CASH


def _remove_leg(st: WheelState, leg: ShortLeg) -> None:
    # OTM/主动平仓的 short Call 只释放 lot allocation；ITM 关仓另见 settlement。
    if leg.option_type == "C" and leg.contracts > 0 and st.lots:
        release_call_cover(st.lots, leg.contracts * OPTION_CONTRACT_SIZE_BTC)
    st.shorts = [s for s in st.shorts if s is not leg]


def _short_profit_pct(leg: ShortLeg, current_mark: float) -> float:
    if leg.entry_mark <= 0:
        return 0.0
    return (leg.entry_mark - current_mark) / leg.entry_mark


def _settle_expired_legs(
    st: WheelState,
    date: pd.Timestamp,
    spot: float,
    cfg: WheelConfig,
    spec: InversePerpSpec,
    ds: str,
    actions: list[StrategyAction],
) -> list[str]:
    logs: list[str] = []
    # perp_size_btc 不再用于 Put takeover 定仓（数量由到期 Put 合约数决定）。
    _ = cfg
    # 精确到交割时刻（到期日 08:00 UTC）：之前 date-only 的 dte<=0 会在到期日
    # 08:00 之前把旧腿提前结算，还可能再开一笔同日到期腿。
    expired = [leg for leg in st.shorts if settlement_due(leg.quote.expiration_utc, date)]
    if not expired:
        return logs

    # 用结算前的 perp 状态决定生命周期，避免逐腿交替开/平导致的顺序依赖
    # （同日周 Put + 周 Call 都 ITM 时，结果曾随 st.shorts 插入顺序而变）。
    pre_perp = st.perp_contracts
    # 周 Put ITM 且结算前无 Perp → 按实际合约数开合成敞口（可多笔 lot）
    put_takeovers: list[tuple[ShortLeg, float, str]] = []
    # 周 Call ITM 且结算前有 Perp → 仅关闭该 Call 对应比例的 Perp
    call_close_btc = 0.0
    call_close_settle = 0.0

    # Phase 1：批量现金结算所有到期腿，记录唯一的 perp 转移意图。
    for leg in expired:
        if expiry_date(leg.quote.expiry_str) < coerce_date(date):
            # 数据缺口/周末导致晚于到期日才结算：按运行日 spot 近似，可能偏离真实到期结算价。
            logger.warning(
                "腿 %s 到期日 %s 迟至 %s 才结算，按当日 spot 近似 payoff",
                leg.quote.raw_symbol, leg.quote.expiry_str, ds,
            )
        payoff = option_payoff_btc(spot, leg.quote.strike, leg.option_type)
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
            },
        ))

        itm = settlement > 0
        if leg.tenor == "weekly" and leg.option_type == "P" and itm and pre_perp <= 0:
            put_takeovers.append((leg, settlement, settlement_event_id))
        elif leg.tenor == "weekly" and leg.option_type == "C" and itm and pre_perp > 0:
            call_close_btc += leg.contracts * OPTION_CONTRACT_SIZE_BTC
            call_close_settle += settlement
        else:
            tag = "日权" if leg.tenor == "daily" else "周期权"
            state = "ITM" if itm else "OTM"
            logs.append(f"{tag} {leg.option_type} {leg.quote.raw_symbol} 到期 {state}，现金结算 {settlement:.4f} BTC")
        _remove_leg(st, leg)

    # Phase 2：据结算前状态一次性施加 perp 转移——call 平仓优先于 put 开仓。
    # ITM Call 只关闭对应比例的合成敞口；OTM Call 已在 _remove_leg 中释放 allocation。
    if call_close_btc > 0 and pre_perp > 0:
        open_btc = btc_exposure_from_contracts(pre_perp, spot, spec)
        # cover 守恒：平仓量须为其余未到期 short Call 保留 perp 对冲，否则残余
        # Call 在 perp 被全平后变裸卖（rally 后 perp BTC 敞口缩小，可能 < 到期
        # Call 名义，旧逻辑 close_btc=min(call, open) 会把 perp 平光）。
        remaining_call_btc = sum(
            leg.contracts * OPTION_CONTRACT_SIZE_BTC
            for leg in st.shorts
            if leg.option_type == "C" and leg.contracts > 0
        )
        close_btc = min(call_close_btc, max(open_btc - remaining_call_btc, 0.0))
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
            f"周期 Call 到期 ITM 现金结算 {call_close_settle:.4f} BTC "
            f"→ 平 Perp 敞口 {close_btc:.4f} BTC"
        )
        if remaining_call_btc > 0 and close_btc < call_close_btc - 1e-12:
            logs.append(
                f"为 {remaining_call_btc:.4f} BTC 未到期 short Call 保留 perp cover，"
                f"少平 {call_close_btc - close_btc:.4f} BTC"
            )
    elif put_takeovers and pre_perp <= 0:
        total_synth = 0.0
        total_settlement = 0.0
        basis = 0.0
        for leg, settlement, event_id in put_takeovers:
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
                "source_put_contracts": sum(leg.contracts for leg, _, _ in put_takeovers),
                "lot_ids": [lot.lot_id for lot in st.lots[-len(put_takeovers):]],
            },
        ))
        logs.append(
            f"周期 Put 到期 ITM 现金结算 {total_settlement:.4f} BTC "
            f"→ 多 Perp {st.perp_contracts:.0f} 张 "
            f"(synthetic {total_synth:.4f} BTC, basis {st.basis_strike:.0f})"
        )

    return logs


def portfolio_margin_btc(
    st: WheelState,
    spot: float,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    cfg: WheelConfig | None = None,
    regime: str = "normal",
    *,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
    limit_kind: str = "new_risk",
) -> tuple[float, float, float]:
    cfg = cfg or WheelConfig()
    mc = cfg.margin or MarginConfig()
    spec = cfg.perp_spec or get_perp_spec(PERP_INSTRUMENT)
    mm = estimate_portfolio_mm(
        _short_refs(st), spot=spot, perp_contracts=st.perp_contracts,
        tail=tail, tail_contracts=tail_contracts, spec=spec, mc=mc,
        extra_longs=extra_longs,
    )
    if limit_kind == "reduce":
        limit = mc.reduce_mm_pct_for(regime)
    else:
        limit = mc.max_mm_pct_for(regime)
    return mm, mm_utilization(mm, mc, regime), limit


def _trim_wind_legs(
    st: WheelState,
    trend: str,
    regime: str,
    snap: OptionChainSnapshot,
    ds: str,
    actions: list[StrategyAction],
) -> list[str]:
    if regime != "volatile" or trend == "range":
        return []
    logs: list[str] = []
    wp = _weekly_leg(st, "P")
    wc = _weekly_leg(st, "C")
    for leg in list(st.shorts):
        # 审计 E2：快照缺腿时回退 leg.quote.mark（与 _check_daily_take_profit 对称），
        # 避免 REST 缺口 + 上涨趋势时漏平裸/亏 Call。
        cur = _quote_from_snap(snap, leg.quote.raw_symbol)
        mark = cur.mark if cur is not None else leg.quote.mark
        if trend == "up" and leg.option_type == "C" and not (leg is wc and st.perp_contracts > 0):
            cost = mark * leg.contracts
            st.premium.force_debit(cost, f"趋势平 Call {leg.quote.raw_symbol}", ds)
            actions.append(StrategyAction(
                date=ds,
                action_type=StrategyActionType.BUY_TO_CLOSE_OPTION,
                symbol=leg.quote.raw_symbol,
                quantity_delta=leg.contracts,
                target_quantity=0.0,
                price_btc=mark,
                cashflow_btc=-cost,
                reason=f"趋势平 Call {leg.quote.raw_symbol}",
                metadata={"trend": trend, "tenor": leg.tenor},
            ))
            _remove_leg(st, leg)
            logs.append(f"单边上涨 → 平逆风 Call {leg.quote.raw_symbol}")
        elif trend == "down" and leg.option_type == "P" and leg is not wp:
            cost = mark * leg.contracts
            st.premium.force_debit(cost, f"趋势平 Put {leg.quote.raw_symbol}", ds)
            actions.append(StrategyAction(
                date=ds,
                action_type=StrategyActionType.BUY_TO_CLOSE_OPTION,
                symbol=leg.quote.raw_symbol,
                quantity_delta=leg.contracts,
                target_quantity=0.0,
                price_btc=mark,
                cashflow_btc=-cost,
                reason=f"趋势平 Put {leg.quote.raw_symbol}",
                metadata={"trend": trend, "tenor": leg.tenor},
            ))
            _remove_leg(st, leg)
            logs.append(f"单边下跌 → 平逆风 Put {leg.quote.raw_symbol}")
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
            cost = cur_mark * leg.contracts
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


def wheel_positions(st: WheelState) -> dict[str, float]:
    pos: dict[str, float] = {}
    for leg in st.shorts:
        sym = leg.quote.raw_symbol
        pos[sym] = pos.get(sym, 0.0) - leg.contracts
    if st.perp_contracts:
        pos[PERP_COL] = st.perp_contracts
    return pos


def _open_short(
    st: WheelState,
    quote: OptionQuote,
    tenor: str,
    option_type: str,
    contracts: float,
    ds: str,
    actions: list[StrategyAction],
    *,
    spot: float | None = None,
    perp_spec: InversePerpSpec | None = None,
    take_profit_pct: float | None = None,
    exit_policy_id: str = "default",
) -> str:
    prem = quote.mark * contracts
    tag = "日权" if tenor == "daily" else "周期权"
    st.shorts.append(ShortLeg(
        quote=quote, entry_mark=quote.mark, tenor=tenor,
        option_type=option_type, contracts=contracts,
        exit_policy_id=exit_policy_id,
        take_profit_pct=take_profit_pct,
    ))
    # Covered Call：把名义分配到 synthetic lot（无 lot 时仅靠 capacity 上限约束）
    if option_type == "C" and contracts > 0 and st.lots:
        allocate_call_cover(st.lots, contracts * OPTION_CONTRACT_SIZE_BTC)
    st.premium.credit(prem, f"卖 {tag} {option_type} {quote.raw_symbol}", ds)
    actions.append(StrategyAction(
        date=ds,
        action_type=StrategyActionType.SELL_TO_OPEN_OPTION,
        symbol=quote.raw_symbol,
        quantity_delta=-contracts,
        target_quantity=-contracts,
        price_btc=quote.mark,
        cashflow_btc=prem,
        reason=f"卖 {tag} {option_type} {quote.raw_symbol}",
        metadata={
            "option_type": option_type,
            "tenor": tenor,
            "delta": quote.delta or 0.0,
            "spot": spot,
            "perp_symbol": perp_spec.symbol if perp_spec else None,
            "exit_policy_id": exit_policy_id,
            "take_profit_pct": take_profit_pct,
        },
    ))
    d = quote.delta or 0
    return (
        f"卖 {option_type} {quote.raw_symbol}（{tag} DTE={quote.dte}）"
        f" ×{contracts:.0f} 张，Δ≈{abs(d):.0%}，权利金 ≈{prem:.4f} BTC"
    )


def _sell_candidates(phase: WheelPhase, regime: str, trend: str) -> list[tuple[str, str]]:
    if regime != "volatile":
        cands: list[tuple[str, str]] = []
        if phase == WheelPhase.CASH:
            cands.append(("P", "weekly"))
        if phase == WheelPhase.LONG_PERP:
            cands.append(("C", "weekly"))
        return cands

    cands = []
    if phase == WheelPhase.CASH:
        cands = [("P", "weekly"), ("C", "weekly"), ("P", "daily"), ("C", "daily")]
    elif phase == WheelPhase.SHORT_PUT:
        cands = [("P", "daily"), ("C", "weekly"), ("C", "daily")]
    elif phase == WheelPhase.LONG_PERP:
        cands = [("C", "weekly"), ("C", "daily"), ("P", "weekly"), ("P", "daily")]
    elif phase == WheelPhase.SHORT_CALL:
        cands = [("C", "daily"), ("P", "weekly"), ("P", "daily")]

    if trend == "up":
        cands = [(o, t) for o, t in cands if o != "C"]
    elif trend == "down":
        cands = [(o, t) for o, t in cands if o != "P"]
    return cands


def _drawdown_dtes(
    price_history: pd.Series | None,
    spot: float,
    st: WheelState,
    daily_max_dte: int,
) -> list[int]:
    dd = drawdown_pct(price_history, spot) if price_history is not None else 0.0
    dtes: list[int] = []
    for _, dte in drawdown_put_targets(dd):
        tenor = "daily" if dte <= daily_max_dte else "weekly"
        if _has_leg(st, "P", tenor):
            continue
        if dte not in dtes:
            dtes.append(dte)
    return dtes


@dataclass
class _SellContext:
    state: WheelState
    snapshot: OptionChainSnapshot
    spot: float
    config: WheelConfig
    regime: str
    trend: str
    tenor_bias: str
    min_premium: float
    iv_multiplier: float
    sell_mode: str
    tail: OptionQuote | None
    tail_contracts: float
    perp_spec: InversePerpSpec
    margin: MarginConfig
    date_string: str
    actions: list[StrategyAction]


def _candidate_size(
    context: _SellContext,
    quote: OptionQuote,
    *,
    multiplier: float = 1.0,
) -> float:
    return size_short_leg(
        quote,
        context.spot,
        _short_refs(context.state),
        perp_contracts=context.state.perp_contracts,
        tail=context.tail,
        tail_contracts=context.tail_contracts,
        spec=context.perp_spec,
        mc=context.margin,
        regime=context.regime,
        iv_multiplier=context.iv_multiplier * multiplier,
    )


def _sell_regular_candidates(context: _SellContext) -> list[str]:
    logs: list[str] = []
    st = context.state
    cfg = context.config
    candidates = _sell_candidates(st.phase, context.regime, context.trend)
    for option_type, tenor in candidates:
        if not prefer_tenor(tenor, context.tenor_bias) or _has_leg(st, option_type, tenor):
            continue
        target_delta = cfg.put_delta if option_type == "P" else cfg.call_delta
        quote = pick_sell_leg(
            context.snapshot.quotes,
            option_type,
            tenor=tenor,
            weekly_dte=cfg.weekly_dte,
            daily_max_dte=cfg.daily_max_dte,
            mode=context.sell_mode,
            target_delta=target_delta,
            min_premium_btc=context.min_premium,
            max_delta=cfg.max_sell_delta,
            minimum_hours_to_expiry=cfg.min_hours_to_expiry,
            max_spread_pct=cfg.max_entry_spread_pct,
        )
        if quote is None:
            continue
        # 备兑约束：持有多头 Perp 时卖 Call，行权价不得低于接货成本 basis_strike，
        # 否则把上行封顶在成本之下（锁定亏损区间）。日权/周期权同样适用。
        covered_call_below_basis = (
            option_type == "C"
            and st.perp_contracts > 0
            and quote.strike < st.basis_strike
        )
        if covered_call_below_basis:
            continue

        contracts = _candidate_size(context, quote)
        # 数量守恒：未 wing 的 short Call 合计不得超过 synthetic/perp cover。
        # IV multiplier 只能在可分配 cover 内缩小，不能把 covered 放大成裸空。
        # 审计 E4/F1：perp=0 时旧门控 `if perp>0` 整段跳过 → 裸卖 Call；且该 Call
        # 因无 lot 永不进 matched，后续 Put takeover 建 lot 后 capacity 仍看不见它。
        if option_type == "C":
            if st.perp_contracts <= 0:
                contracts = 0.0
            else:
                capacity = call_cover_capacity_btc(
                    st.lots, st.shorts, st.perp_contracts, context.spot, context.perp_spec,
                )
                contracts = min(contracts, capacity)
                if contracts < context.margin.min_contracts:
                    contracts = 0.0
        if contracts <= 0:
            _, utilization, limit = portfolio_margin_btc(
                st,
                context.spot,
                context.tail,
                context.tail_contracts,
                cfg,
                context.regime,
            )
            if option_type == "C":
                logs.append(f"跳过卖 {option_type} {tenor}：无剩余 synthetic cover")
            else:
                logs.append(f"跳过卖 {option_type} {tenor}：MM 上限 ({utilization:.0%}/{limit:.0%})")
            continue
        logs.append(
            _open_short(
                st,
                quote,
                tenor,
                option_type,
                contracts,
                context.date_string,
                context.actions,
                spot=context.spot,
                perp_spec=context.perp_spec,
                take_profit_pct=(
                    cfg.volatile_daily_take_profit_pct if tenor == "daily" else None
                ),
                exit_policy_id="daily_take_profit" if tenor == "daily" else "default",
            )
        )
    return logs


def _sell_drawdown_candidates(
    context: _SellContext,
    price_history: pd.Series | None,
) -> list[str]:
    logs: list[str] = []
    cfg = context.config
    st = context.state
    for target_dte in _drawdown_dtes(price_history, context.spot, st, cfg.daily_max_dte):
        quote = pick_sell_leg_at_dte(
            context.snapshot.quotes,
            "P",
            target_dte,
            mode=context.sell_mode,
            target_delta=cfg.put_delta,
            min_premium_btc=context.min_premium,
            max_delta=cfg.max_sell_delta,
            minimum_hours_to_expiry=cfg.min_hours_to_expiry,
            max_spread_pct=cfg.max_entry_spread_pct,
        )
        if quote is None:
            continue
        contracts = _candidate_size(context, quote, multiplier=cfg.drawdown_size_multiplier)
        if contracts <= 0:
            continue
        tenor = "daily" if target_dte <= cfg.daily_max_dte else "weekly"
        message = _open_short(
            st,
            quote,
            tenor,
            "P",
            contracts,
            context.date_string,
            context.actions,
            spot=context.spot,
            perp_spec=context.perp_spec,
            take_profit_pct=(
                cfg.volatile_daily_take_profit_pct if tenor == "daily" else None
            ),
            exit_policy_id="daily_take_profit" if tenor == "daily" else "default",
        )
        logs.append(f"{message} [下跌分批 {target_dte}D]")
    return logs


def _open_new_short_legs(
    context: _SellContext,
    iv_rank: float,
    price_history: pd.Series | None,
) -> list[str]:
    # NaN 安全：nan < min 为 False 会错误放行卖单；改用 not (>= min)，让缺失信号也阻断开仓。
    if not (iv_rank >= context.config.iv_rank_min):
        return []
    return (
        _sell_regular_candidates(context)
        + _sell_drawdown_candidates(context, price_history)
    )


def run_wheel_day(
    st: WheelState,
    date: pd.Timestamp,
    snap: OptionChainSnapshot,
    spot: float,
    iv_rank: float,
    cfg: WheelConfig,
    regime: str = "normal",
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    price_history: pd.Series | None = None,
    atm_iv: float | None = None,
    return_actions: bool = False,
    delivery_price: float | None = None,
) -> (
    tuple[WheelState, dict[str, float], list[str]]
    | tuple[WheelState, dict[str, float], list[str], list[StrategyAction]]
):
    logs: list[str] = []
    actions: list[StrategyAction] = []
    spec = cfg.perp_spec or get_perp_spec(PERP_INSTRUMENT)
    mc = cfg.margin or MarginConfig()
    ds = str(date.date())

    _refresh_short_quotes(st, snap, spot, date)

    carcass = regime == "volatile" and detect_carcass(
        snap, spot, atm_iv,
        iv_min_pct=cfg.carcass_iv_min_pct,
        spread_min_pct=cfg.carcass_spread_min_pct,
    )
    if carcass:
        logs.append("捡尸体模式：高 IV + 薄盘口")

    trend = detect_trend(price_history, lookback=cfg.trend_lookback)
    tenor_bias = vol_tenor_bias(price_history)

    # 结算价优先用交易所交割价（delivery_price）；缺省回落当日决策 spot。
    # 两条路径（回测 engine 用 delivery，wheel 曾用 spot）价差可翻转 ITM/OTM（P1-11）。
    settle_spot = float(delivery_price) if delivery_price is not None and delivery_price > 0 else spot
    logs.extend(_settle_expired_legs(st, date, settle_spot, cfg, spec, ds, actions))
    sync_phase(st)

    logs.extend(_check_daily_take_profit(st, snap, cfg, regime, ds, carcass, actions))
    logs.extend(_trim_wind_legs(st, trend, regime, snap, ds, actions))

    sync_phase(st)

    min_prem = cfg.min_sell_premium_btc
    if carcass:
        min_prem = carcass_min_premium(min_prem)
    iv_mult = iv_contract_multiplier(
        atm_iv, carcass=carcass, carcass_max_mult=cfg.carcass_max_iv_mult,
    )
    sell_mode = "premium_only" if carcass else cfg.sell_mode
    sell_context = _SellContext(
        state=st,
        snapshot=snap,
        spot=spot,
        config=cfg,
        regime=regime,
        trend=trend,
        tenor_bias=tenor_bias,
        min_premium=min_prem,
        iv_multiplier=iv_mult,
        sell_mode=sell_mode,
        tail=tail,
        tail_contracts=tail_contracts,
        perp_spec=spec,
        margin=mc,
        date_string=ds,
        actions=actions,
    )
    logs.extend(_open_new_short_legs(sell_context, iv_rank, price_history))

    sync_phase(st)
    if return_actions:
        return st, wheel_positions(st), logs, actions
    return st, wheel_positions(st), logs


def wheel_config_from_dict(cfg: dict) -> WheelConfig:
    w = cfg.get("wheel", {})
    fac = cfg.get("factor", {})
    perp_sym = get_perp_symbol(cfg)
    return WheelConfig(
        put_delta=w.get("put_delta", 0.25),
        call_delta=w.get("call_delta", 0.25),
        perp_size_btc=w.get("perp_size_btc", 1.0),
        iv_rank_min=fac.get("iv_rank_min", 0.30),
        perp_spec=get_perp_spec(perp_sym, cfg),
        sell_mode=w.get("sell_mode", "premium"),
        min_sell_premium_btc=w.get("min_sell_premium_btc", 0.01),
        max_sell_delta=w.get("max_sell_delta", 0.35),
        weekly_dte=w.get("weekly_dte", 7),
        daily_max_dte=w.get("daily_max_dte", 3),
        volatile_daily_take_profit_pct=w.get("volatile_daily_take_profit_pct", 0.80),
        carcass_iv_min_pct=w.get("carcass_iv_min_pct", 100.0),
        carcass_spread_min_pct=w.get("carcass_spread_min_pct", 0.08),
        carcass_max_iv_mult=w.get("carcass_max_iv_mult", 3.0),
        carcass_take_profit_floor_pct=w.get("carcass_take_profit_floor_pct", 0.65),
        drawdown_size_multiplier=w.get("drawdown_size_multiplier", 0.8),
        trend_lookback=w.get("trend_lookback", 10),
        min_hours_to_expiry=w.get("min_hours_to_expiry", 0.0),
        max_entry_spread_pct=w.get("max_entry_spread_pct", 0.15),
        margin=margin_config_from_dict(cfg),
    )
