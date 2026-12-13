"""
组合风险度量：压力损失预算（stress budget）+ Portfolio Margin 近似

本地「MM」= max(span_lite 标记压力, 场景冲击损失, delivery-risk floor)，语义是
**压力损失**（在一个与持有期挂钩的崩盘/暴涨情景下组合会亏多少 BTC），不是交易所
维持保证金。交易所保证金可行性由实盘闸门单独用 Deribit simulate_portfolio 校验
（margin.exchange_mm_limit，见 run_trade/margin_gate.py）。

崩盘深度按持有期缩放（2026-12 硬伤审查 #1，ADR D-6）：每条短腿在其剩余期限内
的 k-sigma 下跌 ``1 − exp(−k·σ·√T)``，σ = max(stress_vol_floor, 该腿 mark_iv)，
深度夹在 [crash_min_shock, crash_max_shock]。旧模型对 7 天周权也按固定 −90% 到期
情景计价，1 张裸卖 Put 计 ~9.4 BTC，10% 预算下 1 BTC 账户永远开不出仓——系统空转。

BTC 本位（ADR btc-base-wheel）：场景损失与 delivery floor 都计入 perp 盈亏——空
perp（持有的 USD）在崩盘中的盈利覆盖同名义 Put，在暴涨中的亏损（有界，≤ USD/S₀）
进入上涨情景；定仓 size_short_leg 按组合总压力直接二分，允许「不增加最坏损失」
的有覆盖腿在预算已被 USD 占满时仍可开出。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import exp, sqrt
from typing import Any

from config.schema import DEFAULTS, section_default
from models.instruments import PERP_COL
from models.option_math import (
    black_scholes_delta,
    black_scholes_price_btc,
    coerce_utc,
    expiry_date,
    expiry_timestamp_utc,
    hours_to_expiry,
    is_settled,
    option_payoff_btc,
    parse_option_symbol,
)
from models.perp import InversePerpSpec, btc_exposure_from_contracts, perp_pnl_btc
from models.symbols import OptionQuote

logger = logging.getLogger(__name__)

# legacy 别名去重：每次 margin_config_from_dict 都会触发 fallback 读取，不去重会在
# 日频/回测循环里刷屏。同一别名整个进程只告警一次。
_WARNED_LEGACY_KEYS: set[str] = set()


def _warn_legacy_key(legacy_path: str, new_path: str) -> None:
    if legacy_path not in _WARNED_LEGACY_KEYS:
        _WARNED_LEGACY_KEYS.add(legacy_path)
        logger.warning("配置键 %s 已弃用，请改用 %s（本进程仅提示一次）", legacy_path, new_path)

# 场景网格的形状（相对崩盘深度 d / 暴涨幅度 r 的分位）：最深点恰为 −d，保证
# delivery floor 与场景网格在同一 S_min 上对齐；中间档覆盖 short call / perp 的
# 非单调损失。绝对深度由 crash_shock_pct 按持有期与波动率决定。
_CRASH_GRID_FRACTIONS: tuple[float, ...] = (1.0, 0.75, 0.5, 0.25)
_RALLY_GRID_FRACTIONS: tuple[float, ...] = (0.25, 0.5, 1.0)
# 暴涨幅度上限：short call 的 BTC 负债 (S−K)/S 有界（≤1 BTC/张），+300% 之后
# 边际为零，再加深只浪费场景点。
_MAX_RALLY_SHOCK = 3.0


@dataclass
class MarginConfig:
    equity_btc: float = 1.0
    # P1-13：回测里 sizing 若用静态 equity_btc，会在亏损路径按「满血权益」定仓、
    # 与实盘（每轮读 API 实时 equity）行为分叉。dynamic_equity_btc 由回测循环
    # 每日写入当日 NAV；None 时回落 equity_btc（实盘/离线默认值不变）。
    dynamic_equity_btc: float | None = None
    max_mm_pct_calm: float = 0.10
    max_mm_pct_volatile: float = 0.30
    # Phase 4：新开风险与紧急减仓上限分离；volatile 降低新风险而非放大。
    # 预算语义（硬伤审查 #1）：持有期崩盘情景下的压力损失 / 权益。默认值与
    # config/schema.DEFAULTS 一致——它们是风险偏好旋钮，不是交易所保证金率。
    new_risk_limit_calm: float = 0.35
    new_risk_limit_volatile: float = 0.20
    emergency_reduce_limit: float = 0.75
    # legacy：旧闸门「本地 vs 交易所分歧超容差取保守上界」——两者是不同量纲
    # （压力损失 vs 维持保证金），分歧恒超容差，闸门实际从未用到交易所数字。
    # 现闸门分别校验两者（exchange_mm_limit），此字段仅为旧配置兼容保留。
    pm_divergence_tolerance: float = 0.50
    # 交易所 simulate_portfolio 维持保证金 / 权益上限（保证金可行性，远离强平）。
    exchange_mm_limit: float = 0.50
    contracts_per_leg: float = 1.0
    # 每腿目标名义 = 权益 × leg_notional_pct（BTC，1 张 = 1 BTC 名义）。>0 时覆盖
    # 绝对张数 contracts_per_leg，使定仓随权益缩放（硬伤审查 #1：100 BTC 账户
    # 也只卖 1 张）；0 = 旧绝对张数语义（外部手写 cfg 兼容，default.yaml 开 1.0）。
    leg_notional_pct: float = 0.0
    min_contracts: float = 0.1
    contingency_btc: float = 0.01
    price_shock: float = 0.175
    vol_shock_up: float = 0.45
    tail_mm_offset: float = 0.35
    perp_mm_rate: float = 0.01
    # 持有期崩盘情景（ADR D-6）：深度 = clamp(1 − exp(−k·σ·√T), min, max)。
    # 默认 k=5、σ≥80%：7 天 ≈ −42.5%（≈ 2020-03 / 2021-05 的周度最大跌幅），
    # 1–3 天按 −30% 跳空下限，30 天 ≈ −67%，上限保留旧 −90%。
    stress_sigmas: float = 5.0
    stress_vol_floor: float = 0.80
    crash_min_shock: float = 0.30
    crash_max_shock: float = 0.90
    # 无短期权（纯 perp / 纯 wing）组合的压力持有期（天）：调仓间隔 + 处置延迟。
    stress_horizon_days: float = 7.0

    def max_mm_pct_for(self, regime: str = "normal") -> float:
        """开仓/新风险门控：使用 new_risk_limit（volatile 更紧）。"""
        if regime == "volatile":
            return self.new_risk_limit_volatile
        return self.new_risk_limit_calm

    def reduce_mm_pct_for(self, regime: str = "normal") -> float:
        """紧急减仓容许上限：不低于 new_risk_limit，默认可到 emergency_reduce_limit。"""
        return max(self.max_mm_pct_for(regime), self.emergency_reduce_limit)

    def effective_mm_cap_for(self, regime: str = "normal") -> float:
        """开仓 + 强平的一致上限：max(new_risk_limit, emergency_reduce_limit)。

        设计审查 finding #3：new_risk 通过但 emergency 不通过时，系统会「允许开仓
        但立即强平」——逻辑上不一致。size_short_leg 应用此上限而非单独 new_risk。
        """
        return max(self.max_mm_pct_for(regime), self.emergency_reduce_limit)

    @property
    def sizing_equity_btc(self) -> float:
        """定仓/门控用权益：回测循环写入的当日 NAV 优先，否则静态 equity_btc。"""
        return self.dynamic_equity_btc if self.dynamic_equity_btc is not None else self.equity_btc

    def leg_target_contracts(self) -> float:
        """每腿目标张数：leg_notional_pct>0 时随权益缩放，否则绝对 contracts_per_leg。"""
        if self.leg_notional_pct > 0:
            return max(self.sizing_equity_btc, 0.0) * self.leg_notional_pct
        return self.contracts_per_leg


def margin_config_from_dict(cfg: dict) -> MarginConfig:
    m = cfg.get("margin", {})
    a = cfg.get("account", {})
    w = cfg.get("wheel", {})
    # legacy 别名：仅作旧 account.yaml 的默认值来源，读到即打点提示新键名（不删，
    # 外部配置仍可跑）；仓库内 default.yaml / account.example.yaml 均未提供这些键。
    if "max_mm_pct" in m:
        _warn_legacy_key("margin.max_mm_pct", "margin.max_mm_pct_calm")
    if "pm_divergence_tolerance" in m:
        _warn_legacy_key("margin.pm_divergence_tolerance", "margin.exchange_mm_limit")
    if "itm_put_mm_factor" in m:
        # 理论审查 #7：价内卖 Put 风险更大，旧 0.45 折扣方向反了，已删除（键被忽略）
        _warn_legacy_key("margin.itm_put_mm_factor", "（已删除，价内 Put 不再打折）")

    def _d(key: str):
        return section_default("margin", key, m)

    # legacy max_mm_pct_*：仅在 new_risk_limit_* 缺省时充当默认值来源；volatile
    # 新风险永不被静默抬到 ceiling（B1）——取 min(legacy ceiling, 出厂默认)。
    default_calm = DEFAULTS["margin"]["new_risk_limit_calm"]
    default_volatile = DEFAULTS["margin"]["new_risk_limit_volatile"]
    calm = m.get("max_mm_pct_calm", m.get("max_mm_pct", default_calm))
    volatile = m.get("max_mm_pct_volatile", default_volatile)
    if "contracts" in w and "contracts_per_leg" not in m:
        _warn_legacy_key("wheel.contracts", "margin.contracts_per_leg")
    return MarginConfig(
        equity_btc=a.get("equity_btc", DEFAULTS["account"]["equity_btc"]),
        max_mm_pct_calm=calm,
        max_mm_pct_volatile=volatile,
        new_risk_limit_calm=m.get("new_risk_limit_calm", calm),
        new_risk_limit_volatile=m.get(
            "new_risk_limit_volatile", min(float(volatile), float(default_volatile)),
        ),
        emergency_reduce_limit=_d("emergency_reduce_limit"),
        pm_divergence_tolerance=m.get("pm_divergence_tolerance", 0.50),
        exchange_mm_limit=_d("exchange_mm_limit"),
        contracts_per_leg=m.get("contracts_per_leg", w.get("contracts", DEFAULTS["margin"]["contracts_per_leg"])),
        # 手写 cfg 缺省走旧绝对张数语义（0.0）；default.yaml 显式开启按权益缩放。
        leg_notional_pct=m.get("leg_notional_pct", 0.0),
        min_contracts=_d("min_contracts"),
        contingency_btc=_d("contingency_btc"),
        price_shock=_d("price_shock"),
        vol_shock_up=_d("vol_shock_up"),
        tail_mm_offset=_d("tail_mm_offset"),
        perp_mm_rate=_d("perp_mm_rate"),
        stress_sigmas=_d("stress_sigmas"),
        stress_vol_floor=_d("stress_vol_floor"),
        crash_min_shock=_d("crash_min_shock"),
        crash_max_shock=_d("crash_max_shock"),
        stress_horizon_days=_d("stress_horizon_days"),
    )


# ---------------------------------------------------------------------------
# 持有期崩盘情景（ADR D-6）
# ---------------------------------------------------------------------------


def _leg_move(dte_days: float, iv: float | None, mc: MarginConfig) -> float:
    """k·σ·√T（对数收益幅度）；T 至少 1 天，σ 至少 stress_vol_floor。"""
    sigma = max(mc.stress_vol_floor, float(iv or 0.0))
    years = max(float(dte_days), 1.0) / 365.0
    return mc.stress_sigmas * sigma * sqrt(years)


def _stress_moves(shorts: list[ShortLegRef], mc: MarginConfig, *, include_perp: bool) -> list[float]:
    moves = [_leg_move(leg.quote.dte, leg.quote.mark_iv, mc) for leg in shorts if leg.contracts > 0]
    if include_perp or not moves:
        # 无短期权（纯 perp / 纯 wing）或含 perp：按 stress_horizon_days 的地板波动率计
        moves.append(_leg_move(mc.stress_horizon_days, None, mc))
    return moves


def crash_shock_pct(
    shorts: list[ShortLegRef],
    mc: MarginConfig | None = None,
    *,
    include_perp: bool = False,
) -> float:
    """组合崩盘深度（正数，0.425 = 现价下跌 42.5%）。

    逐腿取「该腿剩余期限 × 该腿波动率」的 k-sigma 下跌，组合取最深者（所有腿在
    同一 spot 情景下联合计价，保守）；夹在 [crash_min_shock, crash_max_shock]。
    """
    mc = mc or MarginConfig()
    move = max(_stress_moves(shorts, mc, include_perp=include_perp))
    depth = 1.0 - exp(-move)
    return min(max(depth, mc.crash_min_shock), mc.crash_max_shock)


def rally_shock_pct(
    shorts: list[ShortLegRef],
    mc: MarginConfig | None = None,
    *,
    include_perp: bool = False,
) -> float:
    """组合暴涨幅度（正数，对称的 k-sigma 上行）；下限 crash_min_shock，上限 +300%。"""
    mc = mc or MarginConfig()
    move = max(_stress_moves(shorts, mc, include_perp=include_perp))
    return min(max(exp(move) - 1.0, mc.crash_min_shock), _MAX_RALLY_SHOCK)


def stress_spot_shocks(
    shorts: list[ShortLegRef],
    mc: MarginConfig | None = None,
    *,
    include_perp: bool = False,
) -> tuple[float, ...]:
    """持有期情景网格：(−d, −0.75d, −0.5d, −0.25d, 0, +0.25r, +0.5r, +r)。"""
    d = crash_shock_pct(shorts, mc, include_perp=include_perp)
    r = rally_shock_pct(shorts, mc, include_perp=include_perp)
    downs = tuple(-d * f for f in _CRASH_GRID_FRACTIONS)
    ups = tuple(r * f for f in _RALLY_GRID_FRACTIONS)
    return (*downs, 0.0, *ups)


def crash_floor_spot(
    shorts: list[ShortLegRef],
    spot: float,
    mc: MarginConfig | None = None,
    *,
    include_perp: bool = False,
) -> float:
    """delivery floor 的计价点 S_min = spot × (1 − 崩盘深度)。

    include_perp 与场景网格同口径（含 perp 时深度按 stress_horizon_days 取更深者），
    保证 floor 的 S_min 恰是场景网格的最深点。
    """
    return spot * (1.0 - crash_shock_pct(shorts, mc, include_perp=include_perp))


def _short_option_stress_mm(
    quote: OptionQuote,
    spot: float,
    contracts: float,
    mc: MarginConfig,
    shorts: list[ShortLegRef] | None = None,
) -> float:
    """单腿 mark 压力（span_lite 分量）。

    理论审查 #7：旧实现对价内卖 Put 乘 itm_put_mm_factor=0.45——价内风险更大，
    折扣方向反了（只是恰被 max() 里的 floor 盖住才未生效）。已删除，价内价外同口径。
    """
    if quote.mark <= 0 or contracts <= 0:
        return 0.0
    return _stress_core(quote, spot, contracts, mc)


def _stress_core(quote: OptionQuote, spot: float, contracts: float, mc: MarginConfig) -> float:
    mark = quote.mark
    delta = abs(quote.delta or 0.25)
    dte = max(quote.dte, 1)
    # 短 DTE gamma 逼近：vol_shock_up*(30/dte) 在 dte=1 时达 14.5x，远超真实 vega
    # （BS vega ~sqrt(T)），会饿死日权腿的定仓；封顶到与长 DTE 同量级的合理上限。
    vega_mult = min(1.0 + mc.vol_shock_up * (30.0 / min(dte, 30.0)), 3.0)

    # 压力乘数对 put/call 对称：|δ| 越小的远 OTM 腿在不利方向冲击下价格相对爆炸
    # 越大（short put 的危险方向是下跌，与 short call 的上涨镜像），分母必须是 |δ|。
    # 旧 put 分支用 1−|δ| 方向算反：远 OTM put 反而拿最小乘数，span 低估 4–40 倍。
    price_mult = 1.0 + mc.price_shock / max(delta, 0.05)

    stressed = mark * price_mult * vega_mult
    per_contract = max(stressed, mark * 1.5) + mc.contingency_btc
    return per_contract * contracts


def _tail_covers_short_put(short_put: OptionQuote, tail: OptionQuote | None) -> bool:
    if tail is None:
        return False
    if short_put.option_type != "P" or tail.option_type != "P":
        return False
    return expiry_date(tail.expiry_str) >= expiry_date(short_put.expiry_str)


def _tail_hedged_short_put_mm(
    quote: OptionQuote,
    spot: float,
    contracts: float,
    mc: MarginConfig,
    shorts: list[ShortLegRef],
    tail: OptionQuote | None,
    tail_contracts: float,
) -> float:
    if not _tail_covers_short_put(quote, tail) or tail_contracts <= 0:
        return _short_option_stress_mm(quote, spot, contracts, mc, shorts=shorts)

    covered = min(contracts, tail_contracts)
    uncovered = max(contracts - covered, 0.0)
    uncovered_mm = (
        _short_option_stress_mm(quote, spot, uncovered, mc, shorts=shorts)
        if uncovered > 0 else 0.0
    )
    covered_core = _short_option_stress_mm(quote, spot, covered, mc, shorts=shorts)
    if spot <= 0 or tail is None:
        return uncovered_mm + covered_core

    width_btc = max(quote.strike - tail.strike, 0.0) / spot
    spread_cap = (width_btc + mc.contingency_btc) * covered
    discount_floor = covered_core * (1.0 - mc.tail_mm_offset)
    covered_mm = min(covered_core, max(spread_cap, discount_floor))
    return uncovered_mm + covered_mm


def _perp_mm(contracts: float, spot: float, spec: InversePerpSpec, mc: MarginConfig) -> float:
    if contracts == 0 or spot <= 0:
        return 0.0
    notional_btc = abs(btc_exposure_from_contracts(contracts, spot, spec))
    return notional_btc * mc.perp_mm_rate


@dataclass
class ShortLegRef:
    quote: OptionQuote
    contracts: float


def stress_legs_from_positions(
    positions: Mapping[str, float],
    *,
    spot: float,
    now: Any,
    mc: MarginConfig | None = None,
    quotes: Mapping[str, OptionQuote] | None = None,
) -> tuple[list[ShortLegRef], float, OptionQuote | None, float, list[tuple[OptionQuote, float]]]:
    """由交易所实际仓位构造压力损失估算腿（无 strategy 上下文时兜底，如 --adopt-state 当天）。

    - 已过交割时刻（08:00 UTC）的期权自动忽略，与 committed strategy 路径一致；
    - 优先使用 quotes 中提供的实时 OptionQuote；否则按合约名解析 strike/expiry/type，
      用 stress_vol_floor 经 Black-Scholes 合成保守估值与 delta；
    - 多头期权按「长到期 Put 优先作 tail，其余全进 extra_longs」拆出，支持同向多条保护翼。
    """
    mc = mc or MarginConfig()
    now_utc = coerce_utc(now)
    shorts: list[ShortLegRef] = []
    longs: list[tuple[OptionQuote, float]] = []
    perp_contracts = 0.0

    for sym, raw_qty in sorted(positions.items()):
        qty = float(raw_qty)
        if abs(qty) <= 1e-9:
            continue
        if sym == PERP_COL:
            perp_contracts += qty
            continue

        quote = quotes.get(sym) if quotes is not None else None
        if quote is not None:
            if is_settled(quote.expiration_utc, now_utc):
                continue
        else:
            parsed = parse_option_symbol(sym)
            if parsed is None:
                logger.warning("无法解析期权合约 %s，跳过压力损失估算", sym)
                continue
            if is_settled(parsed.expiry_str, now_utc):
                continue
            exp_utc = expiry_timestamp_utc(parsed.expiry_str)
            t_years = max(hours_to_expiry(exp_utc, now_utc), 0.0) / (365.0 * 24.0)
            iv = mc.stress_vol_floor
            mark = black_scholes_price_btc(spot, parsed.strike, t_years, iv, parsed.option_type)
            delta = black_scholes_delta(spot, parsed.strike, t_years, iv, parsed.option_type)
            quote = OptionQuote(
                raw_symbol=sym,
                underlying=parsed.underlying,
                expiry_str=parsed.expiry_str,
                strike=parsed.strike,
                option_type=parsed.option_type,
                mark_price=mark,
                mark_iv=iv,
                delta=delta,
                index_price=spot,
                timestamp=now_utc,
                expiration_timestamp=exp_utc,
            )

        if qty < 0:
            shorts.append(ShortLegRef(quote=quote, contracts=abs(qty)))
        else:
            longs.append((quote, qty))

    if not longs:
        return shorts, perp_contracts, None, 0.0, []

    put_indices = [i for i, (q, _c) in enumerate(longs) if q.option_type == "P"]
    primary_idx = max(put_indices, key=lambda i: (longs[i][0].expiry_str, longs[i][1])) if put_indices else 0
    tail, tail_contracts = longs[primary_idx]
    extra_longs = [item for i, item in enumerate(longs) if i != primary_idx]
    return shorts, perp_contracts, tail, tail_contracts, extra_longs


def estimate_span_lite_mm(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    perp_contracts: float = 0.0,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
) -> float:
    """旧 span_lite：基于 mark multiplier 的压力近似（不含到期 payoff 场景）。"""
    mc = mc or MarginConfig()
    mm = _perp_mm(perp_contracts, spot, spec, mc) if spec else 0.0

    available_tail_contracts = tail_contracts
    for leg in shorts:
        if leg.quote.option_type == "P":
            usable_tail = available_tail_contracts if _tail_covers_short_put(leg.quote, tail) else 0.0
            leg_mm = _tail_hedged_short_put_mm(
                leg.quote, spot, leg.contracts, mc, shorts, tail, usable_tail,
            )
            available_tail_contracts = max(available_tail_contracts - min(leg.contracts, usable_tail), 0.0)
        else:
            leg_mm = _short_option_stress_mm(
                leg.quote, spot, leg.contracts, mc, shorts=shorts,
            )
        mm += leg_mm

    # 多头 tail / call-wing 是已付清资产：Deribit 对净多头期权收 0 维持保证金，
    # 其 mark 已计入账户权益。把 mark 以正号累加进 MM 是把资产当负债（审计 C1）——
    # 它会抬高 span 分量、压缩 mm_headroom_btc，使「为卖 Put 买的对冲反过来压低
    # 卖 Put 定仓」5–30%（高 IV 捡尸体档位最严重）。多头的贬值风险已由
    # scenario_shock_loss_btc 用到期 payoff 正确扣减（loss -= payoff*long_c）。
    return max(mm, 0.0)


def scenario_shock_loss_btc(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    perp_contracts: float = 0.0,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    spot_shocks: tuple[float, ...] | None = None,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
    mc: MarginConfig | None = None,
) -> float:
    """全组合在 spot 场景下的最大 BTC 冲击损失（短腿 payoff − 长翼 − Perp PnL）。

    spot_shocks 缺省时用持有期情景网格（stress_spot_shocks，ADR D-6）；显式传入
    则按给定网格计价（单元测试 / 自定义压力集）。
    """
    if spot <= 0:
        return 0.0
    if spot_shocks is None:
        spot_shocks = stress_spot_shocks(
            shorts, mc, include_perp=spec is not None and perp_contracts != 0.0,
        )

    # 审计 F2：保护翼须不早于所覆盖短腿到期，否则已结算/无法覆盖仍被全额扣减，
    # 崩盘损失低估并绕过 new_risk / force-reduce。与 span 路径 `_tail_covers_short_put`
    # 的到期守卫对齐；按 option_type 匹配同向短腿的最晚到期。
    def _long_covers_any_short(long_q: OptionQuote) -> bool:
        long_exp = expiry_date(long_q.expiry_str)
        for leg in shorts:
            if leg.quote.option_type != long_q.option_type:
                continue
            if long_exp >= expiry_date(leg.quote.expiry_str):
                return True
        # 无同向短腿时仍计入（纯多头保护 / 遗留 tail）——仅拒绝「先于短腿到期」
        return not any(leg.quote.option_type == long_q.option_type for leg in shorts)

    longs: list[tuple[OptionQuote, float]] = []
    if tail is not None and tail_contracts > 0 and _long_covers_any_short(tail):
        longs.append((tail, tail_contracts))
    for long_q, long_c in extra_longs or ():
        if long_q is not None and long_c > 0 and _long_covers_any_short(long_q):
            longs.append((long_q, long_c))

    worst = 0.0
    for shock in spot_shocks:
        shocked = spot * (1.0 + shock)
        if shocked <= 0:
            continue
        loss = 0.0
        for leg in shorts:
            # 短腿：冲击下的到期 BTC 负债（inverse payoff）
            loss += option_payoff_btc(shocked, leg.quote.strike, leg.quote.option_type) * leg.contracts
        for long_q, long_c in longs:
            loss -= option_payoff_btc(shocked, long_q.strike, long_q.option_type) * long_c
        if spec is not None and perp_contracts != 0.0:
            # 多头 Perp 在下跌场景亏损 → 增加 shock loss
            pnl = perp_pnl_btc(perp_contracts, spot, shocked, spec)
            loss -= pnl
        worst = max(worst, max(loss, 0.0))
    return worst


# ---------------------------------------------------------------------------
# Delivery risk floor（D 24 拆分）：配对贪心 / 已覆盖计价 / 未覆盖计价三段分离，
# 各自独立可测；delivery_risk_floor_btc 仅做编排。
# ---------------------------------------------------------------------------

# 腿聚合键：同 (strike, expiry) 的多笔腿（含 tail 与 extra_longs 重叠）合并额度。
_LegKey = tuple[float, str]


def _collect_long_puts(
    tail: OptionQuote | None,
    tail_contracts: float,
    extra_longs: list[tuple[OptionQuote, float]] | None,
) -> list[tuple[OptionQuote, float]]:
    """收集可参与覆盖的 long put（tail + wing/extra_longs），过滤非 put / 非正张数。"""
    long_puts: list[tuple[OptionQuote, float]] = []
    if tail is not None and tail.option_type == "P" and tail_contracts > 0:
        long_puts.append((tail, tail_contracts))
    for long_q, long_c in extra_longs or ():
        if long_q is not None and long_q.option_type == "P" and long_c > 0:
            long_puts.append((long_q, long_c))
    return long_puts


def _aggregate_put_qty(legs: Iterable[tuple[OptionQuote, float]]) -> dict[_LegKey, float]:
    """按 (strike, expiry) 聚合 put 张数（忽略非正张数）。"""
    remaining: dict[_LegKey, float] = {}
    for quote, qty in legs:
        if qty > 0:
            key = (quote.strike, quote.expiry_str)
            remaining[key] = remaining.get(key, 0.0) + qty
    return remaining


def _short_put_remaining(shorts: list[ShortLegRef]) -> dict[_LegKey, float]:
    """聚合 short put 张数；call 腿不参与交割下限（其危险方向是上涨，无 S→0 发散）。"""
    return _aggregate_put_qty(
        (leg.quote, leg.contracts) for leg in shorts if leg.quote.option_type == "P"
    )


def _pair_candidates(
    short_remaining: dict[_LegKey, float],
    long_remaining: dict[_LegKey, float],
) -> list[tuple[float, _LegKey, _LegKey]]:
    """枚举合法 (width, short_key, long_key) 配对候选，按 width 降序排序。

    合法性：long 行权价严格更低（width > 0）且 long 不早于 short 到期
    ——与 scenario 路径 `_tail_covers_short_put` 的到期守卫一致。
    """
    candidates: list[tuple[float, _LegKey, _LegKey]] = []
    for skey in short_remaining:
        s_strike, s_expiry = skey
        s_exp = expiry_date(s_expiry)
        for lkey, lqty in long_remaining.items():
            l_strike, l_expiry = lkey
            if lqty <= 0 or l_strike >= s_strike or expiry_date(l_expiry) < s_exp:
                continue
            candidates.append((s_strike - l_strike, skey, lkey))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def _pair_covers(
    shorts: list[ShortLegRef],
    long_puts: list[tuple[OptionQuote, float]],
) -> tuple[list[tuple[float, float]], dict[_LegKey, float]]:
    """按配对 width 降序贪心分配覆盖额度（P0-1 定稿的最保守优先序）。

    cover 对 short 是无差别的 1:1 张数抵扣，把有限 long 额度用在 width 最大
    的配对上，得到的下界最紧（最保守）。返回 (配对列表 [(covered, width)],
    未覆盖 short 余量)；贪心耗尽的腿留在余量 dict 中但值为 0。
    """
    short_remaining = _short_put_remaining(shorts)
    long_remaining = _aggregate_put_qty(long_puts)

    pairs: list[tuple[float, float]] = []
    for width, skey, lkey in _pair_candidates(short_remaining, long_remaining):
        s_rem = short_remaining.get(skey, 0.0)
        l_rem = long_remaining.get(lkey, 0.0)
        if s_rem <= 0 or l_rem <= 0:
            continue
        covered = min(s_rem, l_rem)
        pairs.append((covered, width))
        short_remaining[skey] = s_rem - covered
        long_remaining[lkey] = l_rem - covered
    return pairs, short_remaining


def _floor_from_pairs(pairs: list[tuple[float, float]], s_min: float) -> float:
    """被覆盖部分的交割风险：S ≤ K_l 时净负债 covered×(K_s−S)/S − covered×(K_l−S)/S
    = covered×(K_s−K_l)/S 关于 S 递减，在崩盘计价点 S_min 取 covered×width/S_min；
    S_min 落在 (K_l, K_s) 之间时真实负债 (K_s−S_min)/S_min 更小，width/S_min 是其
    保守上界。"""
    return sum(covered * width / s_min for covered, width in pairs)


def _floor_uncovered(short_remaining: dict[_LegKey, float], s_min: float) -> float:
    """未覆盖 short put：按该腿在崩盘计价点 S_min 的真实 BTC 负债
    qty×max(K−S_min, 0)/S_min 计入（不加 equity 截断——截断会让已超仓组合与
    贴边组合算出同一 floor，force-reduce 的边际差分失效，仓位减不下去；equity
    量级由定仓/门控在 headroom 侧控制）。

    硬伤审查 #1：旧式 qty×K/S_min 比真实负债恒多 1 BTC/张（K/S − (K−S)/S = 1）。
    −90% 深度下只高估 ~11%，持有期深度（−30%~−60%）下会高估 100%~200%。"""
    return sum(
        qty * max(strike - s_min, 0.0) / s_min
        for (strike, _expiry), qty in short_remaining.items()
        if qty > 0
    )


def delivery_risk_floor_btc(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
    mc: MarginConfig | None = None,
    perp_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
) -> float:
    """inverse 短 Put 的交割风险下限：BTC 负债按 (K−S)/S 随 S 下跌加速放大，
    在持有期崩盘计价点 S_min（crash_floor_spot，ADR D-6）上闭式计价。

    与场景网格的区别：只按 long put 与 short put 1:1 配对给对冲额度（多出来的
    long / 更高行权价的 long 不抵扣），是结构性保守下界。

    编排（D 24 拆分）：收集 long put → `_pair_covers` 贪心配对 →
    `_floor_from_pairs`（covered×width/S_min）+ `_floor_uncovered`
    （qty×(K−S_min)/S_min）。覆盖判定与 scenario 路径一致：long 须不早于 short 到期。

    perp 在 S_min 的盈亏一并计入（BTC 本位 ADR）：空 perp（持有的 USD）在崩盘中
    赚 N(1/S_min − 1/S)，恰好覆盖同名义 Put 的 (K−S)/S 发散——不计入会把「有 USD
    覆盖的 Put」当裸 Put，USD 阶段永远卖不出 Put；多头 perp 的亏损同理加重 floor。
    """
    if spot <= 0:
        return 0.0
    include_perp = spec is not None and perp_contracts != 0.0
    s_min = crash_floor_spot(shorts, spot, mc, include_perp=include_perp)
    pairs, uncovered = _pair_covers(shorts, _collect_long_puts(tail, tail_contracts, extra_longs))
    floor = _floor_from_pairs(pairs, s_min) + _floor_uncovered(uncovered, s_min)
    if include_perp:
        floor -= perp_pnl_btc(perp_contracts, spot, s_min, spec)
    return max(floor, 0.0)


def estimate_portfolio_mm(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    perp_contracts: float = 0.0,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
) -> float:
    """组合 MM = max(span_lite, scenario shock loss, delivery-risk floor)。

    确保 short inverse Put 在深度下跌时的真实 BTC payoff 进入风险度量；
    delivery floor 闭式补上场景网格截断不到的 S→0 发散尾部。
    """
    mc = mc or MarginConfig()
    span = estimate_span_lite_mm(
        shorts,
        spot=spot,
        perp_contracts=perp_contracts,
        tail=tail,
        tail_contracts=tail_contracts,
        spec=spec,
        mc=mc,
        extra_longs=extra_longs,
    )
    shock = scenario_shock_loss_btc(
        shorts,
        spot=spot,
        perp_contracts=perp_contracts,
        tail=tail,
        tail_contracts=tail_contracts,
        spec=spec,
        extra_longs=extra_longs,
        mc=mc,
    )
    floor = delivery_risk_floor_btc(
        shorts,
        spot=spot,
        tail=tail,
        tail_contracts=tail_contracts,
        extra_longs=extra_longs,
        mc=mc,
        perp_contracts=perp_contracts,
        spec=spec,
    )
    return max(span, shock, floor)


def mm_headroom_btc(mc: MarginConfig, current_mm: float, regime: str = "normal") -> float:
    cap = mc.max_mm_pct_for(regime)
    return max(mc.sizing_equity_btc * cap - current_mm, 0.0)


def mm_utilization(current_mm: float, mc: MarginConfig, regime: str = "normal") -> float:
    """返回 MM / 权益（占权益比例），非「相对 regime 上限的利用率」。

    regime 参数当前未使用（保留以备将来按 cap 归一化）；wheel 实际门控用的是
    mm_headroom_btc（正确），此函数仅用于日志展示——注意分母是权益而非 cap。
    """
    equity = mc.sizing_equity_btc
    if equity <= 0:
        return 1.0
    return current_mm / equity


def size_short_leg(
    quote: OptionQuote,
    spot: float,
    shorts: list[ShortLegRef],
    *,
    perp_contracts: float = 0.0,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
    regime: str = "normal",
    iv_multiplier: float = 1.0,
) -> float:
    """新短腿的最大可开张数：开仓后组合压力损失不超过上限（直接二分）。

    上限 L：
    - 当前压力 ≤ new_risk 上限 → L = new_risk 上限；
    - 当前已超 new_risk 但未超紧急线 → L = 当前压力，只允许「不增加压力」的腿
      （BTC 本位 USD 阶段：空 perp 的上涨情景常已占满预算，有 USD 覆盖的 Put 不增
      加组合最坏损失，必须允许卖出，否则 Wheel 卡在 USD 阶段无法换回币）；
    - 已超紧急线 → 0（交给 force-reduce）。

    压力 MM(s) = max(span, 场景, floor) 对新增张数 s 是凸函数（线性 / 线性函数的
    max / 分段线性凸），MM(0) = 当前压力 ≤ L，所以 {s : MM(s) ≤ L} 是含 0 的区间，
    二分得到的是精确最大可行张数——取代旧「headroom / 平均斜率」近似（旧近似对
    span 分量按单腿相加，会把不增加组合最坏损失的有覆盖腿误判为占满预算）。
    """
    mc = mc or MarginConfig()

    def stress(extra: float) -> float:
        legs = list(shorts)
        if extra > 0:
            legs.append(ShortLegRef(quote, extra))
        return estimate_portfolio_mm(
            legs, spot=spot, perp_contracts=perp_contracts,
            tail=tail, tail_contracts=tail_contracts, spec=spec, mc=mc,
        )

    equity = mc.sizing_equity_btc
    cap_new = equity * mc.max_mm_pct_for(regime)
    cap_emergency = equity * mc.effective_mm_cap_for(regime)
    current = stress(0.0)
    if current <= cap_new + 1e-12:
        limit = cap_new
    elif current <= cap_emergency + 1e-12:
        limit = current
    else:
        return 0.0
    if limit <= 0:
        return 0.0

    target = mc.leg_target_contracts() * iv_multiplier
    if target < mc.min_contracts:
        return 0.0
    if stress(target) <= limit + 1e-12:
        return target
    lo, hi = 0.0, target
    # 终态精度对齐 min_contracts 的百分之一：0.1 张门槛附近，过粗的步进会把
    # 「恰好可行」的 size 截到 0（test_risk_rejection 用例）。
    precision = max(mc.min_contracts, 1e-9) * 0.01
    for _ in range(64):
        if hi - lo < precision:
            break
        mid = (lo + hi) / 2
        if stress(mid) <= limit + 1e-12:
            lo = mid
        else:
            hi = mid
    return lo if lo >= mc.min_contracts else 0.0
