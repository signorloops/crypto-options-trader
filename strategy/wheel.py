"""
Wheel 收租引擎（BTC 本位）

账户计价单位是 BTC，Wheel 在「币」与「USD」两种现金之间轮转（ADR btc-base-wheel）：

    CASH（全币）──卖备兑 Call──▶ SHORT_CALL ──Call ITM：以 K 卖币──▶ HOLD_USD（空 perp）
        ▲                                                              │
        └────────Put ITM：用 USD 以 K_p 买回币──── SHORT_PUT ◀──卖有 USD 覆盖的 Put

- Call 由手上的币覆盖（每张最多亏 <1 BTC），Put 由手上的 USD（空 perp 名义）覆盖；
  默认不卖裸 Put（币本位下裸 Put 的 BTC 亏损 (K−S)/S 无界）。
- 行权价只按 delta / 权利金前瞻选择，不锚定历史成本（basis 仅作展示）。
- 集成笔记优先级功能（MM/IV档位/趋势/波动属性/捡尸体/下跌分批）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum

import pandas as pd

from models.fees import FeeSchedule
from models.instruments import PERP_COL
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    mm_utilization,
    size_short_leg,
)
from models.option_math import SettlementPrices, resolve_settlement_price
from models.perp import (
    PERP_INSTRUMENT,
    InversePerpSpec,
    get_perp_spec,
    get_perp_symbol,
)
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyAction, StrategyActionType
from strategy.calendar import _premium, pick_sell_leg, pick_sell_leg_at_dte
from strategy.lots import (
    UsdLot,
    call_cover_capacity_btc,
    put_cover_capacity_usd,
)
from strategy.premium_pool import PremiumPool
from strategy.signals import (
    carcass_min_premium,
    detect_carcass,
    detect_trend,
    drawdown_pct,
    drawdown_put_targets,
    iv_contract_multiplier,
    prefer_tenor,
    vol_tenor_bias,
)
from strategy.wheel_lifecycle import _check_daily_take_profit, _settle_expired_legs
from strategy.wheel_ops import _quote_from_snap, _refresh_option_quote, _remove_leg

logger = logging.getLogger(__name__)


class WheelPhase(StrEnum):
    CASH = "cash"              # 全币，无周 Call
    SHORT_CALL = "short_call"  # 全币 + 周备兑 Call（等待以 K 卖币）
    HOLD_USD = "hold_usd"      # 持 USD（空 perp），无周 Put
    SHORT_PUT = "short_put"    # 持 USD + 周 Put（等待以 K_p 买回币）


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
    # 带符号 perp 张数；BTC 本位下只持空 perp（= 持有的 USD），<0。
    perp_contracts: float = 0.0
    # 持 USD 部分的加权卖出价（展示用，不约束行权价——不锚定沉没成本）。
    basis_strike: float = 0.0
    premium: PremiumPool = field(default_factory=PremiumPool)
    # Call 行权「以 K 卖币换 USD」的来源批次（USD 记账，仅来源/成本记录）。
    lots: list[UsdLot] = field(default_factory=list)


@dataclass
class WheelConfig:
    put_delta: float = 0.25
    call_delta: float = 0.25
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
    # 权利金池费用口径（审计 #11）：提供时开仓/买回按 FeeSchedule 估算费记净额，
    # 与实盘 reconciliation（option_fill_cashflow = gross - fee）对齐；None 保持
    # 历史毛额口径（旧测试/研究 yaml 兼容）。
    fees: FeeSchedule | None = None
    # 是否允许卖超出 USD 覆盖的裸 Put（BTC 本位下亏损无界，默认禁止）。
    allow_naked_puts: bool = False


def _refresh_short_quotes(
    st: WheelState,
    snap: OptionChainSnapshot,
    spot: float,
    date: pd.Timestamp,
) -> None:
    """Revalue open legs with the current snapshot or a theoretical fallback."""
    for leg in st.shorts:
        leg.quote = _refresh_option_quote(leg.quote, snap, spot, date)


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
    """相位由持仓推导：持 USD（空 perp）看周 Put，全币看周 Call。"""
    if st.perp_contracts < 0:
        st.phase = WheelPhase.SHORT_PUT if _weekly_leg(st, "P") else WheelPhase.HOLD_USD
    elif _weekly_leg(st, "C"):
        st.phase = WheelPhase.SHORT_CALL
    else:
        st.phase = WheelPhase.CASH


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
    limit = mc.reduce_mm_pct_for(regime) if limit_kind == "reduce" else mc.max_mm_pct_for(regime)
    return mm, mm_utilization(mm, mc, regime), limit


def _trim_wind_legs(
    st: WheelState,
    trend: str,
    regime: str,
    snap: OptionChainSnapshot,
    ds: str,
    actions: list[StrategyAction],
    *,
    fees: FeeSchedule | None = None,
) -> list[str]:
    """急剧波动 + 单边趋势：买回逆风方向的非主腿（主周腿是 Wheel 换仓腿，保留）。

    BTC 本位下两侧都有覆盖（Call←币、Put←USD），逆风规则对称：上涨平非主 Call，
    下跌平非主 Put。
    """
    if regime != "volatile" or trend == "range":
        return []
    logs: list[str] = []
    wp = _weekly_leg(st, "P")
    wc = _weekly_leg(st, "C")
    for leg in list(st.shorts):
        # 审计 E2：快照缺腿时回退 leg.quote.mark（与 _check_daily_take_profit 对称），
        # 避免 REST 缺口 + 上涨趋势时漏平亏损 Call。
        cur = _quote_from_snap(snap, leg.quote.raw_symbol)
        mark = cur.mark if cur is not None else leg.quote.mark
        if trend == "up" and leg.option_type == "C" and leg is not wc:
            cost = mark * leg.contracts + (fees.option_trade_fee_btc(mark, leg.contracts, ds) if fees else 0.0)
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
            cost = mark * leg.contracts + (fees.option_trade_fee_btc(mark, leg.contracts, ds) if fees else 0.0)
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
    fees: FeeSchedule | None = None,
) -> str:
    prem_gross = quote.mark * contracts
    # 净额口径（审计 #11）：与实盘 reconciliation 对齐——池记 mark - 估算费。
    # cashflow_btc（策略动作与 ledger 事件）仍记毛额；费用由回测引擎单列
    # OPTION_TRADE 费用 cashflow，避免双计。
    fee = fees.option_trade_fee_btc(quote.mark, contracts, ds) if fees else 0.0
    prem_net = prem_gross - fee
    tag = "日权" if tenor == "daily" else "周期权"
    st.shorts.append(ShortLeg(
        quote=quote, entry_mark=quote.mark, tenor=tenor,
        option_type=option_type, contracts=contracts,
        exit_policy_id=exit_policy_id,
        take_profit_pct=take_profit_pct,
    ))
    st.premium.credit(prem_net, f"卖 {tag} {option_type} {quote.raw_symbol}", ds)
    actions.append(StrategyAction(
        date=ds,
        action_type=StrategyActionType.SELL_TO_OPEN_OPTION,
        symbol=quote.raw_symbol,
        quantity_delta=-contracts,
        target_quantity=-contracts,
        price_btc=quote.mark,
        cashflow_btc=prem_gross,
        reason=f"卖 {tag} {option_type} {quote.raw_symbol}",
        metadata={
            "option_type": option_type,
            "tenor": tenor,
            "delta": quote.delta or 0.0,
            "spot": spot,
            "perp_symbol": perp_spec.symbol if perp_spec else None,
            "exit_policy_id": exit_policy_id,
            "take_profit_pct": take_profit_pct,
            "fee_btc": fee,
            "net_credit_btc": prem_net,
        },
    ))
    d = quote.delta or 0
    return (
        f"卖 {option_type} {quote.raw_symbol}（{tag} DTE={quote.dte}）"
        f" ×{contracts:.2f} 张，Δ≈{abs(d):.0%}，权利金 ≈{prem_net:.4f} BTC（毛 {prem_gross:.4f}）"
    )


def _sell_candidates(phase: WheelPhase, regime: str, trend: str) -> list[tuple[str, str]]:
    """候选腿（BTC 本位）：全币卖 Call、持 USD 卖 Put；急剧波动时加日权与另一侧。

    另一侧的腿同样要有覆盖（全币时没有 USD → Put 容量为 0 自然跳过；持 USD 且仍有
    余币时可卖 Call），由 _contracts_within_cover 把关。
    """
    if regime != "volatile":
        cands: list[tuple[str, str]] = []
        if phase == WheelPhase.CASH:
            cands.append(("C", "weekly"))
        if phase == WheelPhase.HOLD_USD:
            cands.append(("P", "weekly"))
        return cands

    cands = []
    if phase == WheelPhase.CASH:
        cands = [("C", "weekly"), ("P", "weekly"), ("C", "daily"), ("P", "daily")]
    elif phase == WheelPhase.SHORT_CALL:
        cands = [("C", "daily"), ("P", "weekly"), ("P", "daily")]
    elif phase == WheelPhase.HOLD_USD:
        cands = [("P", "weekly"), ("P", "daily"), ("C", "weekly"), ("C", "daily")]
    elif phase == WheelPhase.SHORT_PUT:
        cands = [("P", "daily"), ("C", "weekly"), ("C", "daily")]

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
    iv_rank: float = 0.0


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


def _iv_rank_gate(iv_rank: float, iv_rank_min: float) -> bool:
    """IV 档位门控：NaN/缺失信号 fail-closed（nan >= min 为 False 会放行，须显式阻断）。"""
    return bool(iv_rank >= iv_rank_min)


def _filter_by_iv(context: _SellContext) -> bool:
    """IV 档位门控（C16 拆分）：iv_rank 低于档位下限时本日不开任何新短腿。"""
    return _iv_rank_gate(context.iv_rank, context.config.iv_rank_min)


def _filter_by_trend(
    candidates: list[tuple[str, str]],
    trend: str,
    *,
    regime: str = "volatile",
) -> list[tuple[str, str]]:
    """趋势逆风腿过滤（C16 拆分）：上涨不追空 Call、下跌不追空 Put。

    与 _sell_candidates 既有语义一致：仅在 volatile regime 生效（normal
    regime 早返回路径本就不做趋势过滤）；"range" 全放行。纯函数、不改顺序。
    """
    if regime != "volatile" or trend not in ("up", "down"):
        return candidates
    blocked = "C" if trend == "up" else "P"
    return [(option_type, tenor) for option_type, tenor in candidates if option_type != blocked]


def _filter_by_premium(
    quote: OptionQuote | None,
    min_premium: float,
    *,
    mode: str = "premium",
) -> bool:
    """权利金门槛过滤（C16 拆分）：卖价（bid 优先，回退 mark）不足门槛则拒绝。

    与 calendar._pick_from_pool 的非 delta 模式同口径：纯函数、不改状态；
    delta 模式不在选腿时卡权利金（保持原行为，mode 一致性）。
    """
    if quote is None:
        return False
    if mode == "delta":
        return True
    return _premium(quote) >= min_premium


def _cover_capacity_contracts(context: _SellContext, option_type: str, quote: OptionQuote) -> float:
    """BTC 本位覆盖上限（张）：Call ≤ 余币，Put ≤ 余 USD / 行权价。

    允许裸 Put（allow_naked_puts）时 Put 不受 USD 约束，只受压力预算约束。
    """
    st = context.state
    if option_type == "C":
        return call_cover_capacity_btc(
            st.shorts, st.perp_contracts, context.margin.sizing_equity_btc,
            context.spot, context.perp_spec,
        )
    if context.config.allow_naked_puts:
        return float("inf")
    if quote.strike <= 0:
        return 0.0
    return put_cover_capacity_usd(st.shorts, st.perp_contracts, context.perp_spec) / quote.strike


def _contracts_within_cover(
    context: _SellContext,
    option_type: str,
    quote: OptionQuote,
    contracts: float,
) -> float:
    """数量守恒：IV multiplier 只能在覆盖内放大，不能把有覆盖的腿放大成裸卖。"""
    contracts = min(contracts, _cover_capacity_contracts(context, option_type, quote))
    return 0.0 if contracts < context.margin.min_contracts else contracts


def _skip_log_for_leg(
    context: _SellContext,
    option_type: str,
    tenor: str,
    quote: OptionQuote,
) -> str:
    """contracts <= 0 时的跳过日志：覆盖耗尽优先归因，否则归因压力预算。"""
    if _cover_capacity_contracts(context, option_type, quote) < context.margin.min_contracts:
        what = "余币" if option_type == "C" else "USD 覆盖"
        return f"跳过卖 {option_type} {tenor}：无剩余{what}"
    _, utilization, limit = portfolio_margin_btc(
        context.state,
        context.spot,
        context.tail,
        context.tail_contracts,
        context.config,
        context.regime,
    )
    return f"跳过卖 {option_type} {tenor}：压力预算上限 ({utilization:.0%}/{limit:.0%})"


def _open_candidate_leg(
    context: _SellContext,
    quote: OptionQuote,
    tenor: str,
    option_type: str,
    contracts: float,
) -> str:
    cfg = context.config
    return _open_short(
        context.state,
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
        fees=cfg.fees,
    )


def _sell_regular_candidates(context: _SellContext) -> list[str]:
    """常规卖出编排（C16 拆分后）：趋势过滤 → 选腿 → 权利金门槛 → 定仓/开仓。

    IV 档位门控在 _open_new_short_legs（_filter_by_iv）先行短路。
    """
    logs: list[str] = []
    st = context.state
    cfg = context.config
    candidates = _filter_by_trend(
        _sell_candidates(st.phase, context.regime, context.trend),
        context.trend,
        regime=context.regime,
    )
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
        if not _filter_by_premium(quote, context.min_premium, mode=context.sell_mode):
            continue

        contracts = _contracts_within_cover(
            context, option_type, quote, _candidate_size(context, quote),
        )
        if contracts <= 0:
            logs.append(_skip_log_for_leg(context, option_type, tenor, quote))
            continue
        logs.append(_open_candidate_leg(context, quote, tenor, option_type, contracts))
    return logs


def _sell_drawdown_candidates(
    context: _SellContext,
    price_history: pd.Series | None,
) -> list[str]:
    """下跌分批卖 Put（BTC 本位：只用手上的 USD 分批买回币）。

    与常规腿同一套趋势过滤：急剧波动 + 下跌趋势当天 _trim_wind_legs 刚买回逆风
    Put，这里不得再卖新 Put（旧实现同日「止损买回 → 再卖」白付两边价差）。
    """
    logs: list[str] = []
    cfg = context.config
    st = context.state
    if not _filter_by_trend([("P", "daily")], context.trend, regime=context.regime):
        return logs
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
        contracts = _contracts_within_cover(
            context, "P", quote,
            _candidate_size(context, quote, multiplier=cfg.drawdown_size_multiplier),
        )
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
            fees=cfg.fees,
        )
        logs.append(f"{message} [下跌分批 {target_dte}D]")
    return logs


def _open_new_short_legs(
    context: _SellContext,
    price_history: pd.Series | None,
) -> list[str]:
    # C16 拆分：IV 档位门控 / 常规腿 / 下跌分批各归其位（NaN fail-closed 在 _filter_by_iv）。
    if not _filter_by_iv(context):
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
    delivery_price: SettlementPrices = None,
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
    # Mapping 形态（实盘交割价表）按各腿到期日逐腿取价（硬伤审查 #6）。
    settle_spot, _exact = resolve_settlement_price(ds.replace("-", ""), delivery_price, spot)
    logs.extend(_settle_expired_legs(st, date, settle_spot, cfg, spec, ds, actions, delivery_price))
    sync_phase(st)

    logs.extend(_check_daily_take_profit(st, snap, cfg, regime, ds, carcass, actions))
    logs.extend(_trim_wind_legs(st, trend, regime, snap, ds, actions, fees=cfg.fees))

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
        iv_rank=iv_rank,
    )
    logs.extend(_open_new_short_legs(sell_context, price_history))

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
        fees=FeeSchedule.from_config(cfg),
        allow_naked_puts=bool(w.get("allow_naked_puts", False)),
    )
