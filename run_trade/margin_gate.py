"""实盘下单前的风险闸门。

两道独立检查（2026-12 硬伤审查 #1，ADR D-5）：

1. 压力损失预算——本地持有期崩盘情景损失 / 权益 ≤ 上限。上限与 ``size_short_leg``
   对齐（opus 深审 P2-3）：目标压力高于当前压力（新增风险）时取 new_risk_limit
   （``max_mm_pct_for``）；不增加压力时取 ``effective_mm_cap_for``（max(new_risk,
   emergency)）。策略层负责 new_risk 门控，此处是对模型/状态漂移的兜底，两层口径一致。
2. 交易所保证金可行性——Deribit simulate_portfolio 维持保证金 / 权益 ≤
   margin.exchange_mm_limit。

任一不过 → 仅当目标「确实降风险」时放行（P1-12：账户不得卡在风险状态）。是否降风险
由风险度量本身判定（opus 深审 P2-1），不再逐腿看符号：

- 目标压力 ≤ 当前压力（两侧同一口径：都按仓位构造腿、共用同一份行情）；
- 目标交易所 MM ≤ 当前交易所 MM；
- 结构前提（必要不充分）：没有新合约，没有任何腿 |仓位| 增加或跨零反手，不拆多头
  保护翼，且至少一条腿在减。

度量取不到时：缺 spot 则不比压力，当前组合 MM 取不到则不比 MM，但至少要有一项实际
比过。目标组合 MM 取不到（API 不可用 / 非空组合返回 ≤0）时仍 fail-closed，唯一例外是
目标已按压力损失与结构前提判定为纯降风险：放行并告警（opus 深审 P2-2 第 1 点——
fail-closed 不得变成「无法减仓」）。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.orders_common import RebalanceResult
from deribit.perp import PerpExecutor
from deribit.planner import achievable_positions
from deribit.portfolio_margin import PortfolioRisk, finite_float, portfolio_risk_btc, simulate_portfolio_mm
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL, QTY_EPS, reaches_threshold
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    stress_legs_from_positions,
)
from models.option_math import is_settled, parse_option_symbol
from models.perp import PERP_INSTRUMENT, InversePerpSpec, get_perp_spec
from models.symbols import OptionQuote
from strategy.lots import OPTION_CONTRACT_SIZE_BTC, short_perp_usd
from strategy.tail_engine.state import _merge_wings, _primary_wing
from strategy.wheel import wheel_positions

logger = logging.getLogger(__name__)

# 风险度量比较的绝对容差（BTC）：同一组合两次计算的浮点误差远小于此。
_RISK_TOL_BTC = 1e-9


def _target_risk(
    cfg: dict,
    *,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    target: dict[str, float],
    strategy: dict | None,
    spot: float | None,
    now: pd.Timestamp | None = None,
    quotes: Mapping[str, OptionQuote] | None = None,
) -> PortfolioRisk:
    """目标组合的压力损失 + 交易所 MM（与预算上限比较的绝对值）。

    审计 A-02：所有分支至少按真实 ``target`` 仓位重建压力并与 ``strategy`` 账本取高，
    防止 ``strategy`` 为空/陈旧而 ``target`` 含额外短腿时压力损失被低估为 0 绕过闸门。
    """
    spot = finite_float(spot)
    if spot is None or spot <= 0:
        exchange = simulate_portfolio_mm(rebalancer.rest, rebalancer.currency, target, spec=perp.spec)
        return PortfolioRisk(stress_btc=0.0, exchange_mm_btc=exchange)
    now_ts = pd.Timestamp.now(tz="UTC") if now is None else now
    spec = perp.spec or get_perp_spec(PERP_INSTRUMENT)
    mc = margin_config_from_dict(cfg)
    effective_quotes = quotes if quotes is not None else _strategy_quotes(strategy)
    pos_stress = _positions_stress_btc(
        target,
        spot=float(spot),
        now=now_ts,
        mc=mc,
        spec=spec,
        quotes=effective_quotes,
    )
    if strategy:
        st, wings = strategy_from_dict(strategy)
        shorts = [ShortLegRef(quote=leg.quote, contracts=leg.contracts) for leg in st.shorts]
        tail, tail_contracts, extra = _primary_wing(wings)
        risk = portfolio_risk_btc(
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
        return PortfolioRisk(
            stress_btc=max(risk.stress_btc, pos_stress),
            exchange_mm_btc=risk.exchange_mm_btc,
        )
    shorts, _, tail, tail_contracts, extra = stress_legs_from_positions(
        target,
        spot=float(spot),
        now=now_ts,
        mc=mc,
        quotes=effective_quotes,
    )
    risk = portfolio_risk_btc(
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
    return PortfolioRisk(
        stress_btc=max(risk.stress_btc, pos_stress),
        exchange_mm_btc=risk.exchange_mm_btc,
    )


def _canonical_position_key(symbol: str) -> tuple[object, str]:
    if symbol == PERP_COL:
        return PERP_COL, PERP_COL
    parsed = parse_option_symbol(symbol)
    if parsed is not None:
        return (parsed.underlying, parsed.expiry_str, float(parsed.strike), parsed.option_type), symbol
    return symbol, symbol


def _strategy_target_drift(
    strategy: dict | None,
    target: Mapping[str, float],
    *,
    option_tolerance: float = 0.1,
    perp_tolerance: float = 1.0,
) -> list[str]:
    """核对非空 strategy 账本与真实 target 仓位是否存在超容差或反向漂移（审计 A-02）。"""
    if strategy is None:
        return []
    st, wings = strategy_from_dict(strategy)
    book = wheel_positions(st)
    _merge_wings(book, wings)

    book_canon: dict[object, float] = {}
    target_canon: dict[object, float] = {}
    labels: dict[object, str] = {}
    for src, dest in ((book, book_canon), (target, target_canon)):
        for sym, qty in src.items():
            key, label = _canonical_position_key(sym)
            dest[key] = dest.get(key, 0.0) + float(qty)
            labels.setdefault(key, label)

    drifts: list[str] = []
    for key in sorted(set(book_canon) | set(target_canon), key=lambda k: labels[k]):
        b_qty = book_canon.get(key, 0.0)
        t_qty = target_canon.get(key, 0.0)
        tol = perp_tolerance if key == PERP_COL else option_tolerance
        sign_flip = abs(b_qty) > QTY_EPS and abs(t_qty) > QTY_EPS and (b_qty > 0) != (t_qty > 0)
        if reaches_threshold(b_qty - t_qty, tol) or sign_flip:
            drifts.append(f"{labels[key]}: strategy={b_qty:+g}, target={t_qty:+g}")
    return drifts


@dataclass(frozen=True)
class _StressComparison:
    """同一口径下当前 / 目标组合的压力损失（BTC），只用来判断风险方向。

    与预算比较的绝对值仍来自 ``_target_risk``（有 strategy 时用其腿）；方向判断
    要求两侧口径一致，所以两侧都由仓位构造腿，行情共用 ``_strategy_quotes``。
    """

    current_btc: float
    target_btc: float

    @property
    def increases(self) -> bool:
        return self.target_btc > self.current_btc + _RISK_TOL_BTC


def _strategy_quotes(strategy: dict | None) -> dict[str, OptionQuote]:
    """目标 strategy 里各腿的行情（短腿 + 保护翼），按合约名索引。

    当前、目标两侧同一合约用同一份行情；只出现在一侧的合约（例如今天全平的腿）
    回落到 stress_legs_from_positions 的 Black-Scholes 合成估值。
    """
    if not strategy:
        return {}
    st, wings = strategy_from_dict(strategy)
    quotes = {leg.quote.raw_symbol: leg.quote for leg in st.shorts}
    for quote, _contracts in wings.values():
        quotes.setdefault(quote.raw_symbol, quote)
    return quotes


def _positions_stress_btc(
    positions: Mapping[str, float],
    *,
    spot: float,
    now: pd.Timestamp,
    mc: MarginConfig,
    spec: InversePerpSpec,
    quotes: Mapping[str, OptionQuote],
) -> float:
    shorts, perp_contracts, tail, tail_contracts, extra = stress_legs_from_positions(
        positions, spot=spot, now=now, mc=mc, quotes=quotes,
    )
    return estimate_portfolio_mm(
        shorts,
        spot=spot,
        perp_contracts=perp_contracts,
        tail=tail,
        tail_contracts=tail_contracts,
        extra_longs=extra,
        spec=spec,
        mc=mc,
    )


def _compare_stress(
    cfg: dict,
    *,
    current: Mapping[str, float] | None,
    target: Mapping[str, float],
    strategy: dict | None,
    spot: float | None,
    now: pd.Timestamp,
    spec: InversePerpSpec,
    quotes: Mapping[str, OptionQuote] | None = None,
) -> _StressComparison | None:
    """当前 vs 目标压力损失；缺 spot、不知道当前仓位（None）或任一侧估算非有限时无法比较，返回 None。

    NaN 与任何阈值比较都为 False：非有限的压力会被读成「不增加」而误享降风险豁免（审计 B-09）。
    """
    spot = finite_float(spot)
    if current is None or spot is None or spot <= 0:
        return None
    mc = margin_config_from_dict(cfg)
    effective_quotes = quotes if quotes is not None else _strategy_quotes(strategy)
    kwargs = {"spot": spot, "now": now, "mc": mc, "spec": spec, "quotes": effective_quotes}
    cmp = _StressComparison(
        current_btc=_positions_stress_btc(current, **kwargs),
        target_btc=_positions_stress_btc(target, **kwargs),
    )
    if not (math.isfinite(cmp.current_btc) and math.isfinite(cmp.target_btc)):
        return None
    return cmp


def _structurally_reduces(current: dict[str, float], target: dict[str, float]) -> bool:
    """净减仓的结构前提（必要不充分，opus 深审 P2-1）。

    遍历 current ∪ target（目标里新开的合约也要查）：没有新合约、没有任何腿
    |仓位| 增加或跨零反手、不减多头期权（拆保护翼），且至少一条腿在减。

    Perp 减仓在结构上允许，但是否降风险交给风险度量判断——BTC 本位下空 perp 是
    短 Put 的 USD 覆盖，减空 perp 而保留短 Put 会抬高压力（旧实现按本函数直接放行）。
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


def _current_exchange_mm(
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    current: dict[str, float],
) -> float | None:
    """当前组合的交易所 MM；取不到或非空组合返回 ≤0（API 异常，审计 D5）→ None。"""
    mm = finite_float(simulate_portfolio_mm(rebalancer.rest, rebalancer.currency, current, spec=perp.spec))
    if mm is None or mm < 0:
        return None
    if mm <= 0 and any(abs(float(v)) > 1e-9 for v in current.values()):
        return None
    return mm


def _coverage_reduction_problem(
    cfg: dict,
    *,
    current: Mapping[str, float] | None,
    target: Mapping[str, float],
    spec: InversePerpSpec,
    now: pd.Timestamp,
) -> str | None:
    """降风险豁免的独立覆盖约束（审计 B-10）：短 Put 的 USD 覆盖不得减少，除非目标仍满足配置下限。

    BTC 本位压力损失对覆盖比例不单调：满覆盖时上涨情景（空 perp 的 BTC 亏损）占主导，缩减空
    perp、保留短 Put 反而让「压力」下降（审计样例 100% → 60% 覆盖，0.457 → 0.299 BTC），
    交易所 MM 又不可得时就被当成纯降风险越限放行。配置下限：``wheel.allow_naked_puts``
    为 false（默认）时须满覆盖；为 true 时不设覆盖下限，只受压力预算约束。
    """
    if current is None:
        return None
    if bool(cfg.get("wheel", {}).get("allow_naked_puts", False)):
        return None
    cur_uncovered = _option_coverage_snapshot(current, spec=spec, now=now)[0]
    tgt_uncovered = _option_coverage_snapshot(target, spec=spec, now=now)[0]
    if tgt_uncovered > cur_uncovered + QTY_EPS:
        return (
            f"短 Put 的 USD 覆盖减少（未覆盖 {cur_uncovered:g} → {tgt_uncovered:g} 张），"
            "且目标不满足满覆盖下限（wheel.allow_naked_puts=false）"
        )
    return None


def _reduction_verdict(
    *,
    structural: bool,
    stress_cmp: _StressComparison | None,
    target_mm: float | None,
    current_mm: float | None,
    coverage_problem: str | None = None,
) -> tuple[bool, str]:
    """按风险度量判定目标是否「确实降风险」，返回 (是否放行, 说明)。

    结构前提必须成立；覆盖约束独立成立（审计 B-10）；可得的每项度量都不得增加，且至少有一项实际比过。
    """
    if not structural:
        return False, "目标有新合约、加仓、反手或拆保护翼，或没有任何腿在减"
    if coverage_problem:
        return False, coverage_problem
    notes: list[str] = []
    compared = 0
    if stress_cmp is not None:
        compared += 1
        notes.append(f"压力损失 {stress_cmp.current_btc:.6f} → {stress_cmp.target_btc:.6f} BTC")
        if stress_cmp.increases:
            return False, f"压力损失上升（{notes[-1]}）"
    else:
        notes.append("压力损失无法比较（缺 spot 或当前仓位）")
    if target_mm is not None and current_mm is not None:
        compared += 1
        notes.append(f"交易所 MM {current_mm:.6f} → {target_mm:.6f} BTC")
        if target_mm > current_mm + _RISK_TOL_BTC:
            return False, f"交易所 MM 上升（{notes[-1]}）"
    else:
        notes.append("交易所 MM 无法比较（API 不可用）")
    if compared == 0:
        return False, "没有任何可比较的风险度量"
    return True, "；".join(notes)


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
    quotes: Mapping[str, OptionQuote] | None = None,
) -> bool:
    """下单前闸门：压力损失预算 + 交易所保证金可行性，见模块 docstring。

    ``current`` 为 None 表示不知道当前仓位：按新增风险处理（上限取 new_risk），
    且不享受降风险豁免。空 dict 表示空仓。
    """
    if summary is None:
        return True

    def _fail_closed(message: str) -> bool:
        if execute:
            logger.warning(f"{message}，拒绝执行")
            return False
        logger.warning(f"警告: {message}")
        return True

    # 审计 B-09：权益 / spot 非有限时比例与上限比较全为 False，会被读成「未超限」放行。
    equity = finite_float(summary.get("equity"))
    if equity is None or equity <= 0:
        return _fail_closed(f"账户权益缺失、非有限或非正（{summary.get('equity')!r}），无法评估保证金与压力预算")
    if spot is not None and finite_float(spot) is None:
        return _fail_closed(f"spot 非有限（{spot!r}），无法评估压力损失")

    now_ts = pd.Timestamp.now(tz="UTC") if now is None else now
    spec = perp.spec or get_perp_spec(PERP_INSTRUMENT)
    risk = _target_risk(
        cfg,
        rebalancer=rebalancer,
        perp=perp,
        target=target,
        strategy=strategy,
        spot=spot,
        now=now_ts,
        quotes=quotes,
    )
    stress_cmp = _compare_stress(
        cfg,
        current=current,
        target=target,
        strategy=strategy,
        spot=spot,
        now=now_ts,
        spec=spec,
        quotes=quotes,
    )
    structural = bool(current) and _structurally_reduces(current or {}, target)
    coverage_problem = _coverage_reduction_problem(cfg, current=current, target=target, spec=spec, now=now_ts)
    opt_tol = float(cfg.get("execution", {}).get("rebalance_threshold", 0.1))
    strategy_drift = _strategy_target_drift(strategy, target, option_tolerance=opt_tol)

    # 非空组合却返回 <=0：API 异常（rate-limit 截断 / simulated_positions 未识别 / 接口 bug），
    # 按「取不到」处理（审计 D5）——否则真实高 MM 组合越过上限被静默执行。
    if not math.isfinite(risk.stress_btc) or risk.stress_btc < 0:
        return _fail_closed(f"目标组合压力损失估算非法（{risk.stress_btc!r}）")
    target_has_positions = any(abs(float(v)) > 1e-9 for v in target.values())
    mm_problem: str | None = None
    if finite_float(risk.exchange_mm_btc) is None or risk.exchange_mm_btc < 0:
        mm_problem = "无法取得有效的 Deribit 目标组合 projected maintenance margin（缺失、非有限或为负）"
    elif target_has_positions and risk.exchange_mm_btc <= 0:
        mm_problem = "目标组合非空但 projected MM<=0（疑似 API 异常）"
    if mm_problem is not None:
        reduces, detail = _reduction_verdict(
            structural=structural, stress_cmp=stress_cmp, target_mm=None, current_mm=None,
            coverage_problem=coverage_problem,
        )
        if reduces:
            logger.warning(f"{mm_problem}；目标为纯降风险（{detail}），放行，仅告警")
            return True
        return _fail_closed(mm_problem)
    target_mm = float(risk.exchange_mm_btc)

    if strategy_drift:
        current_mm = _current_exchange_mm(rebalancer, perp, current or {}) if structural else None
        reduces, detail = _reduction_verdict(
            structural=structural,
            stress_cmp=stress_cmp,
            target_mm=target_mm,
            current_mm=current_mm,
            coverage_problem=coverage_problem,
        )
        if not reduces:
            logger.warning(
                f"目标仓位与策略账本存在漂移（{'; '.join(strategy_drift)}），"
                f"且非纯降风险（{detail}），禁止新增风险，拒绝执行"
            )
            return False

    mc = margin_config_from_dict(cfg)

    def _pct(value: float) -> float:
        return value / equity

    # P2-3：新增风险按 new_risk，与 size_short_leg 一致；不增加压力时按紧急线。
    # 不知道风险方向（无当前仓位或无 spot）时按新增风险处理；无 spot 时压力恒为 0，
    # 上限取哪个都不影响结果。
    adds_risk = stress_cmp is None or stress_cmp.increases
    stress_limit = mc.max_mm_pct_for(regime) if adds_risk else mc.effective_mm_cap_for(regime)
    mm_limit = mc.exchange_mm_limit
    stress_pct = _pct(risk.stress_btc) if risk.stress_btc > 0 else 0.0
    mm_pct = _pct(target_mm) if target_mm > 0 else 0.0
    if stress_cmp is None:
        direction = "风险方向未知，按新增风险"
    elif adds_risk:
        direction = f"新增风险，当前压力 {_pct(stress_cmp.current_btc):.1%}"
    else:
        direction = f"不增加压力，当前压力 {_pct(stress_cmp.current_btc):.1%}"
    logger.info(
        f"目标组合 压力损失: {risk.stress_btc:.6f} BTC ({stress_pct:.1%} / 上限 {stress_limit:.0%}，"
        f"{direction})；交易所 MM: {target_mm:.6f} BTC ({mm_pct:.1%} / 上限 {mm_limit:.0%})"
    )
    breaches = []
    if stress_pct > stress_limit + 1e-12:
        breaches.append("压力损失超预算")
    if mm_pct > mm_limit + 1e-12:
        breaches.append("交易所维持保证金超上限")
    if not breaches:
        return True

    if structural:
        current_mm = _current_exchange_mm(rebalancer, perp, current or {})
        reduces, detail = _reduction_verdict(
            structural=True, stress_cmp=stress_cmp, target_mm=target_mm, current_mm=current_mm,
            coverage_problem=coverage_problem,
        )
        if reduces:
            log = logger.warning if current_mm is None else logger.info
            log(f"目标组合为净降风险（{detail}），越过上限放行：{'；'.join(breaches)}")
            return True
        logger.warning(f"目标组合{'；'.join(breaches)}，且不满足降风险豁免：{detail}，拒绝执行")
        return False

    logger.warning(f"目标组合{'；'.join(breaches)}，拒绝执行")
    return False


def _option_coverage_snapshot(
    positions: Mapping[str, float],
    *,
    spec: InversePerpSpec,
    now: pd.Timestamp,
) -> tuple[float, float, float, float]:
    """从仓位表提取未交割期权覆盖指标：(裸短 Put, 多头 Put, 短 Call, 多头 Call)。"""
    short_puts: list[tuple[float, float]] = []  # (strike, contracts)
    long_puts = 0.0
    short_calls = 0.0
    long_calls = 0.0
    for sym, raw_qty in positions.items():
        if sym == PERP_COL:
            continue
        qty = float(raw_qty)
        if abs(qty) <= QTY_EPS:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None or is_settled(parsed.expiry_str, now):
            continue
        if parsed.option_type == "P":
            if qty < 0:
                short_puts.append((float(parsed.strike), -qty))
            else:
                long_puts += qty
        elif parsed.option_type == "C":
            if qty < 0:
                short_calls += -qty
            else:
                long_calls += qty

    usd = short_perp_usd(float(positions.get(PERP_COL, 0.0)), spec)
    uncovered_puts = 0.0
    for strike, contracts in sorted(short_puts, key=lambda item: -item[0]):
        need = contracts * OPTION_CONTRACT_SIZE_BTC * strike
        used = min(usd, need)
        usd -= used
        if need > used + QTY_EPS and strike > 0:
            uncovered_puts += (need - used) / strike
    return uncovered_puts, long_puts, short_calls, long_calls


def _plan_is_pure_risk_reduction(
    *,
    current: Mapping[str, float],
    achievable: Mapping[str, float],
    option_plan: RebalanceResult,
) -> bool:
    """计划是否只包含买回短腿 / 加买保护（无 C/D 腿、无短腿加仓、无缩减空 perp 覆盖）。"""
    if any(order.phase in {"C", "D"} for order in option_plan.orders):
        return False
    cur_perp = float(current.get(PERP_COL, 0.0))
    ach_perp = float(achievable.get(PERP_COL, 0.0))
    if cur_perp < -QTY_EPS and ach_perp > cur_perp + QTY_EPS:
        return False  # 缩减空 perp 会降低短 Put 的 USD 覆盖
    for sym in set(current) | set(achievable):
        if sym == PERP_COL:
            continue
        cur = float(current.get(sym, 0.0))
        ach = float(achievable.get(sym, 0.0))
        if ach < cur - QTY_EPS and ach < -QTY_EPS:
            return False  # 增加了空头期权
    return True


def post_plan_coverage_problems(
    *,
    target: Mapping[str, float],
    achievable: Mapping[str, float],
    current: Mapping[str, float],
    option_plan: RebalanceResult,
    spec: InversePerpSpec,
    now: pd.Timestamp,
) -> list[str]:
    """规划量化后重建实际可达组合的覆盖校验（审计 B-04）。

    防止保护腿（Phase B）按步长向下取整（如 0.19 → 0.1）或买回/永续被截断后，
    依赖它们的 C/D 腿仍被放行并留下超出原目标预算的未覆盖风险。
    纯降风险计划（仅 A/B 腿、无 C/D、不减覆盖）放行。
    """
    if _plan_is_pure_risk_reduction(current=current, achievable=achievable, option_plan=option_plan):
        return []
    tgt_uncov_p, tgt_long_p, _tgt_short_c, tgt_long_c = _option_coverage_snapshot(
        target, spec=spec, now=now,
    )
    ach_uncov_p, ach_long_p, ach_short_c, ach_long_c = _option_coverage_snapshot(
        achievable, spec=spec, now=now,
    )
    problems: list[str] = []
    if ach_uncov_p > tgt_uncov_p + QTY_EPS:
        problems.append(
            f"量化后 USD 未覆盖短 Put 增加（目标 {tgt_uncov_p:g} → 实际可达 {ach_uncov_p:g}）"
        )
    if ach_long_p + QTY_EPS < tgt_long_p and ach_uncov_p > ach_long_p + QTY_EPS:
        problems.append(
            f"Put 保护腿量化后不足以覆盖裸短 Put（目标多头 {tgt_long_p:g} → 实际可达 {ach_long_p:g}，"
            f"裸短 Put {ach_uncov_p:g}）"
        )
    if ach_long_c + QTY_EPS < tgt_long_c and ach_short_c > ach_long_c + QTY_EPS:
        problems.append(
            f"Call 保护腿量化后不足以覆盖短 Call（目标多头 {tgt_long_c:g} → 实际可达 {ach_long_c:g}，"
            f"短 Call {ach_short_c:g}）"
        )
    return problems


def _positions_differ(a: Mapping[str, float], b: Mapping[str, float]) -> bool:
    return any(
        abs(float(a.get(sym, 0.0)) - float(b.get(sym, 0.0))) > QTY_EPS
        for sym in set(a) | set(b)
    )


def _plan_baseline_positions(
    option_plan: RebalanceResult,
    perp_plan: Mapping[str, object] | None,
    fallback_current: Mapping[str, float] | None,
) -> dict[str, float]:
    """提取规划器在计算本轮订单时实际观测到的持仓快照（复审 R4）。"""
    base: dict[str, float] = {
        sym: float(qty)
        for sym, qty in option_plan.current_positions.items()
        if sym != PERP_COL and abs(float(qty)) > QTY_EPS
    }
    if perp_plan and "current_contracts" in perp_plan and perp_plan["current_contracts"] is not None:
        perp_qty = float(perp_plan["current_contracts"])
    elif fallback_current is not None:
        perp_qty = float(fallback_current.get(PERP_COL, 0.0))
    else:
        perp_qty = 0.0
    if abs(perp_qty) > QTY_EPS:
        base[PERP_COL] = perp_qty
    return base


def _position_drift_details(a: Mapping[str, float], b: Mapping[str, float]) -> list[str]:
    details: list[str] = []
    for sym in sorted(set(a) | set(b)):
        qa = float(a.get(sym, 0.0))
        qb = float(b.get(sym, 0.0))
        if abs(qa - qb) > QTY_EPS:
            details.append(f"{sym}: 决策快照={qa:+g}, 规划快照={qb:+g}")
    return details


def _post_plan_risk_allowed(
    cfg: dict,
    *,
    execute: bool,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    summary: dict | None,
    target: Mapping[str, float],
    current: Mapping[str, float] | None,
    option_plan: RebalanceResult,
    perp_plan: Mapping[str, object] | None,
    regime: str,
    strategy: dict | None = None,
    spot: float | None = None,
    now: pd.Timestamp | None = None,
) -> bool:
    """规划后按同一轮规划持仓快照重建实际可达组合，并复验覆盖、压力损失与交易所 MM（审计 B-04 + 复审 R4）。"""
    plan_current = _plan_baseline_positions(option_plan, perp_plan, current)
    if current is not None and _positions_differ(current, plan_current):
        drifts = "；".join(_position_drift_details(current, plan_current))
        if execute:
            logger.warning("决策快照与规划快照持仓不一致（%s），停止本轮并拒绝执行", drifts)
            return False
        logger.warning("警告：决策快照与规划快照持仓不一致（%s），按规划快照复验", drifts)

    if not option_plan.orders and not perp_plan:
        return True
    achievable = achievable_positions(plan_current, option_plan, perp_plan)
    if not _positions_differ(target, achievable):
        return True

    now_ts = pd.Timestamp.now(tz="UTC") if now is None else now
    spec = getattr(perp, "spec", None) or get_perp_spec(PERP_INSTRUMENT)
    coverage_problems = post_plan_coverage_problems(
        target=target,
        achievable=achievable,
        current=plan_current,
        option_plan=option_plan,
        spec=spec,
        now=now_ts,
    )
    if coverage_problems:
        logger.warning(
            "规划量化后实际可达组合覆盖校验未通过，拒绝执行: %s",
            "；".join(coverage_problems),
        )
        return False

    return _projected_margin_allowed(
        cfg,
        execute=execute,
        rebalancer=rebalancer,
        perp=perp,
        summary=summary,
        target=achievable,
        current=plan_current,
        regime=regime,
        strategy=None,
        spot=spot,
        now=now_ts,
        quotes=_strategy_quotes(strategy),
    )
