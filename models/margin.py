"""
Deribit 保证金估算（Portfolio Margin 近似）

离线模型 = max(span_lite 标记压力, 全组合 spot 场景冲击损失)。
短 inverse Put 的崩盘 BTC payoff 必须进入 shock loss，不能被小额 mark multiplier 掩盖。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from models.option_math import expiry_date, option_payoff_btc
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

# 交接文档 §9 Phase 4 场景集（spot 维）；vol/time/skew 后续可扩展。
# -0.75/-0.90 两档必须保留：inverse 短 Put 的 BTC 负债按 (K−S)/S 随 1/S 发散，
# 最深只到 -60% 时（short 90k + long 50k tail @100k）估算 1.0 BTC，而 -80% 真实
# 净负债 2.0 BTC —— 深崩场景 MM 被低估 ≥2 倍，定仓与 force-reduce 门控全部超配。
DEFAULT_SPOT_SHOCKS: tuple[float, ...] = (
    -0.90, -0.75, -0.60, -0.40, -0.25, -0.15, 0.0, 0.15, 0.30, 0.60,
)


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
    new_risk_limit_calm: float = 0.10
    new_risk_limit_volatile: float = 0.05
    emergency_reduce_limit: float = 1.0
    pm_divergence_tolerance: float = 0.50  # |api-local|/max > 此值则取保守上界
    contracts_per_leg: float = 1.0
    min_contracts: float = 0.1
    contingency_btc: float = 0.01
    price_shock: float = 0.175
    vol_shock_up: float = 0.45
    tail_mm_offset: float = 0.35
    perp_mm_rate: float = 0.01
    itm_put_mm_factor: float = 0.45          # ITM 卖 Put ≈ +F（多头远期），MM 折价近似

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

def margin_config_from_dict(cfg: dict) -> MarginConfig:
    m = cfg.get("margin", {})
    a = cfg.get("account", {})
    w = cfg.get("wheel", {})
    # legacy 别名：仅作旧 account.yaml 的默认值来源，读到即打点提示新键名（不删，
    # 外部配置仍可跑）；仓库内 default.yaml / account.example.yaml 均未提供这些键。
    if "max_mm_pct" in m:
        _warn_legacy_key("margin.max_mm_pct", "margin.max_mm_pct_calm")
    calm = m.get("max_mm_pct_calm", m.get("max_mm_pct", 0.10))
    volatile = m.get("max_mm_pct_volatile", 0.30)
    if "contracts" in w and "contracts_per_leg" not in m:
        _warn_legacy_key("wheel.contracts", "margin.contracts_per_leg")
    return MarginConfig(
        equity_btc=a.get("equity_btc", 1.0),
        max_mm_pct_calm=calm,
        max_mm_pct_volatile=volatile,
        new_risk_limit_calm=m.get("new_risk_limit_calm", calm),
        # 默认 volatile 新风险低于 calm；若配置显式给出则尊重配置。
        new_risk_limit_volatile=m.get("new_risk_limit_volatile", min(float(volatile), 0.05)),
        emergency_reduce_limit=m.get("emergency_reduce_limit", 1.0),
        pm_divergence_tolerance=m.get("pm_divergence_tolerance", 0.50),
        contracts_per_leg=m.get("contracts_per_leg", w.get("contracts", 1.0)),
        min_contracts=m.get("min_contracts", 0.1),
        contingency_btc=m.get("contingency_btc", 0.01),
        price_shock=m.get("price_shock", 0.175),
        vol_shock_up=m.get("vol_shock_up", 0.45),
        tail_mm_offset=m.get("tail_mm_offset", 0.35),
        perp_mm_rate=m.get("perp_mm_rate", 0.01),
        itm_put_mm_factor=m.get("itm_put_mm_factor", 0.45),
    )


def _is_itm_put(quote: OptionQuote, spot: float) -> bool:
    return quote.option_type == "P" and spot < quote.strike


def _short_option_stress_mm(
    quote: OptionQuote,
    spot: float,
    contracts: float,
    mc: MarginConfig,
    shorts: list[ShortLegRef] | None = None,
) -> float:
    mark = quote.mark
    if mark <= 0 or contracts <= 0:
        return 0.0

    if quote.option_type == "P" and _is_itm_put(quote, spot):
        base = _stress_core(quote, spot, contracts, mc)
        return base * mc.itm_put_mm_factor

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


def _tail_contracts_used(shorts: list[ShortLegRef], tail: OptionQuote | None) -> float:
    if tail is None:
        return 0.0
    return sum(
        leg.contracts for leg in shorts
        if _tail_covers_short_put(leg.quote, tail)
    )


def _perp_mm(contracts: float, spot: float, spec: InversePerpSpec, mc: MarginConfig) -> float:
    if contracts == 0 or spot <= 0:
        return 0.0
    notional_btc = abs(btc_exposure_from_contracts(contracts, spot, spec))
    return notional_btc * mc.perp_mm_rate


@dataclass
class ShortLegRef:
    quote: OptionQuote
    contracts: float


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
    spot_shocks: tuple[float, ...] = DEFAULT_SPOT_SHOCKS,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
) -> float:
    """全组合在 spot 场景下的最大 BTC 冲击损失（短腿 payoff − 长翼 − Perp PnL）。"""
    if spot <= 0:
        return 0.0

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
    """被覆盖部分的交割风险：净负债 covered×(K_s−S)/S − covered×(K_l−S)/S
    = covered×(K_s−K_l)/S 关于 S 递减，上确界在场景最深点 S_min 取得。"""
    return sum(covered * width / s_min for covered, width in pairs)


def _floor_uncovered(short_remaining: dict[_LegKey, float], s_min: float) -> float:
    """未覆盖 short put：sup_{S→0} K/S 无界，按该腿在场景最深点 S_min 的发散
    负债 qty×K/S_min 计入（不加 equity 截断——截断会让已超仓组合与贴边组合
    算出同一 floor，force-reduce 的边际差分失效，仓位减不下去；equity 量级
    由定仓/门控在 headroom 侧控制）。"""
    return sum(qty * strike / s_min for (strike, _expiry), qty in short_remaining.items() if qty > 0)


def delivery_risk_floor_btc(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
    mc: MarginConfig | None = None,
) -> float:
    """inverse 短 Put 的交割风险下限：S→0 时 BTC 负债按 (K−S)/S 发散，
    任何有限 spot 场景网格都截断这个上确界——必须闭式兜底（Deribit PM 的
    Minimum Delivery Risk 同样独立于场景网格存在）。

    编排（D 24 拆分）：收集 long put → `_pair_covers` 贪心配对 →
    `_floor_from_pairs`（covered×width/S_min）+ `_floor_uncovered`
    （qty×K/S_min）。覆盖判定与 scenario 路径一致：long 须不早于 short 到期。
    """
    if spot <= 0:
        return 0.0
    s_min = spot * (1.0 + min(DEFAULT_SPOT_SHOCKS))
    pairs, uncovered = _pair_covers(shorts, _collect_long_puts(tail, tail_contracts, extra_longs))
    return _floor_from_pairs(pairs, s_min) + _floor_uncovered(uncovered, s_min)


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
    )
    floor = delivery_risk_floor_btc(
        shorts,
        spot=spot,
        tail=tail,
        tail_contracts=tail_contracts,
        extra_longs=extra_longs,
        mc=mc,
    )
    return max(span, shock, floor)


def mm_headroom_btc(mc: MarginConfig, current_mm: float, regime: str = "normal") -> float:
    cap = mc.max_mm_pct_for(regime)
    equity = mc.dynamic_equity_btc if mc.dynamic_equity_btc is not None else mc.equity_btc
    return max(equity * cap - current_mm, 0.0)


def mm_utilization(current_mm: float, mc: MarginConfig, regime: str = "normal") -> float:
    """返回 MM / 权益（占权益比例），非「相对 regime 上限的利用率」。

    regime 参数当前未使用（保留以备将来按 cap 归一化）；wheel 实际门控用的是
    mm_headroom_btc（正确），此函数仅用于日志展示——注意分母是权益而非 cap。
    """
    equity = mc.dynamic_equity_btc if mc.dynamic_equity_btc is not None else mc.equity_btc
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
    mc = mc or MarginConfig()
    current_mm = estimate_portfolio_mm(
        shorts, spot=spot, perp_contracts=perp_contracts,
        tail=tail, tail_contracts=tail_contracts, spec=spec, mc=mc,
    )
    headroom = mm_headroom_btc(mc, current_mm, regime)

    trial = list(shorts)
    available_tail_contracts = max(tail_contracts - _tail_contracts_used(trial, tail), 0.0)
    if quote.option_type == "P":
        unit_span = _tail_hedged_short_put_mm(
            quote, spot, 1.0, mc, trial, tail, available_tail_contracts,
        )
    else:
        unit_span = _short_option_stress_mm(quote, spot, 1.0, mc, shorts=trial)

    # 边际风险 = span 线性 + shock/floor 在「当前 → 目标张数」区间上的平均斜率。
    # 探测点必须取 target 而非 min_contracts：floor 分段线性、kink 在 cover 耗尽处，
    # 细粒度采样会漏掉拐点后的 uncovered 陡段（对抗复审 P0-1，复现数字见
    # docs/design/deep-crash-margin-floor.md §D-5）。
    target = mc.contracts_per_leg * iv_multiplier
    probe = max(target, max(mc.min_contracts, 1e-9))
    unit_shock = max(
        0.0,
        (
            estimate_portfolio_mm(
                [*trial, ShortLegRef(quote, probe)],
                spot=spot, perp_contracts=perp_contracts,
                tail=tail, tail_contracts=tail_contracts, spec=spec, mc=mc,
            )
            - current_mm
        )
        / probe,
    )
    unit_mm = max(unit_span, unit_shock)
    if unit_mm <= 0:
        return 0.0
    max_by_margin = headroom / unit_mm
    size = min(target, max_by_margin)
    # 凸性校准：shock/floor 斜率沿加仓路径递增，平均斜率仍可能高估可开数量——
    # 二分收缩到「开仓后总 MM ≤ cap」的最大可行张数（上限含 emergency，防
    # 「允许开仓但立即强平」，设计审查 finding #3）。论证与回归用例见
    # docs/design/deep-crash-margin-floor.md §D-5。
    cap = (mc.dynamic_equity_btc if mc.dynamic_equity_btc is not None else mc.equity_btc) * mc.effective_mm_cap_for(regime)
    if size > 0 and cap > 0:
        lo, hi = 0.0, size
        # 终态精度对齐 min_contracts 的百分之一：0.1 张门槛附近，过粗的 1/32
        # 步进会把「恰好可行」的 size 截到 0（test_risk_rejection 用例）。
        precision = max(mc.min_contracts, 1e-9) * 0.01
        for _ in range(64):
            mid = (lo + hi) / 2
            if hi - lo < precision:
                break
            trial_mm = estimate_portfolio_mm(
                [*trial, ShortLegRef(quote, mid)],
                spot=spot, perp_contracts=perp_contracts,
                tail=tail, tail_contracts=tail_contracts, spec=spec, mc=mc,
            )
            if trial_mm <= cap + 1e-12:
                lo = mid
            else:
                hi = mid
        size = min(size, lo)
    if size < mc.min_contracts:
        return 0.0
    return size
