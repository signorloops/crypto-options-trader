"""
Deribit 保证金估算（Portfolio Margin 近似）

Deribit 实盘用 PME 情景矩阵算 MM；离线 span_lite + ITM Put≈-F 备兑组合识别。
"""

from __future__ import annotations

from dataclasses import dataclass

from deribit.inverse_perp import InversePerpSpec
from models.option_math import expiry_date
from models.symbols import OptionQuote


@dataclass
class MarginConfig:
    equity_btc: float = 1.0
    max_mm_pct_calm: float = 0.10
    max_mm_pct_volatile: float = 0.30
    contracts_per_leg: float = 1.0
    min_contracts: float = 0.1
    contingency_btc: float = 0.01
    price_shock: float = 0.175
    vol_shock_up: float = 0.45
    tail_mm_offset: float = 0.35
    perp_mm_rate: float = 0.01
    itm_put_mm_factor: float = 0.45          # ITM 卖 Put 按 -F 计，MM 打折
    covered_put_spread_factor: float = 0.15  # 已有 ITM 卖 Put（≈-F）再卖 Put，PM 按备兑/价差计

    def max_mm_pct_for(self, regime: str = "normal") -> float:
        if regime == "volatile":
            return self.max_mm_pct_volatile
        return self.max_mm_pct_calm


def margin_config_from_dict(cfg: dict) -> MarginConfig:
    m = cfg.get("margin", {})
    a = cfg.get("account", {})
    w = cfg.get("wheel", {})
    return MarginConfig(
        equity_btc=a.get("equity_btc", 1.0),
        max_mm_pct_calm=m.get("max_mm_pct_calm", m.get("max_mm_pct", 0.10)),
        max_mm_pct_volatile=m.get("max_mm_pct_volatile", 0.30),
        contracts_per_leg=m.get("contracts_per_leg", w.get("contracts", 1.0)),
        min_contracts=m.get("min_contracts", 0.1),
        contingency_btc=m.get("contingency_btc", 0.01),
        price_shock=m.get("price_shock", 0.175),
        vol_shock_up=m.get("vol_shock_up", 0.45),
        tail_mm_offset=m.get("tail_mm_offset", 0.35),
        perp_mm_rate=m.get("perp_mm_rate", 0.01),
        itm_put_mm_factor=m.get("itm_put_mm_factor", 0.45),
        covered_put_spread_factor=m.get(
            "covered_put_spread_factor",
            m.get("strangle_extra_put_factor", 0.15),
        ),
    )


def _mark(q: OptionQuote) -> float:
    return q.mark_price or q.mid_price or 0.0


def _is_itm_put(quote: OptionQuote, spot: float) -> bool:
    return quote.option_type == "P" and spot < quote.strike


def _itm_put_contracts(shorts: list["ShortLegRef"], spot: float) -> float:
    return sum(
        leg.contracts for leg in shorts
        if _is_itm_put(leg.quote, spot)
    )


def _short_option_stress_mm(
    quote: OptionQuote,
    spot: float,
    contracts: float,
    mc: MarginConfig,
    shorts: list["ShortLegRef"] | None = None,
) -> float:
    mark = _mark(quote)
    if mark <= 0 or contracts <= 0:
        return 0.0

    shorts = shorts or []
    itm_put_cap = _itm_put_contracts(shorts, spot)

    if quote.option_type == "P" and _is_itm_put(quote, spot):
        base = _stress_core(quote, spot, contracts, mc)
        return base * mc.itm_put_mm_factor

    if quote.option_type == "P" and itm_put_cap > 0:
        covered = min(contracts, itm_put_cap)
        wing = max(contracts - covered, 0.0)
        wing_mm = _stress_core(quote, spot, wing, mc) if wing > 0 else 0.0
        cov_mm = covered * mc.contingency_btc * mc.covered_put_spread_factor
        return wing_mm + cov_mm

    return _stress_core(quote, spot, contracts, mc)


def _stress_core(quote: OptionQuote, spot: float, contracts: float, mc: MarginConfig) -> float:
    mark = _mark(quote)
    delta = abs(quote.delta or 0.25)
    dte = max(quote.dte, 1)
    vega_mult = 1.0 + mc.vol_shock_up * (30.0 / min(dte, 30.0))

    if quote.option_type == "P":
        price_mult = 1.0 + mc.price_shock / max(1.0 - delta, 0.05)
    else:
        price_mult = 1.0 + mc.price_shock / max(delta, 0.05)

    stressed = mark * price_mult * vega_mult
    per_contract = max(stressed, mark * 1.5) + mc.contingency_btc
    return per_contract * contracts


def _long_option_mm(quote: OptionQuote, contracts: float) -> float:
    return _mark(quote) * abs(contracts)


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
    shorts: list["ShortLegRef"],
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


def _tail_contracts_used(shorts: list["ShortLegRef"], tail: OptionQuote | None) -> float:
    if tail is None:
        return 0.0
    return sum(
        leg.contracts for leg in shorts
        if _tail_covers_short_put(leg.quote, tail)
    )


def _perp_mm(contracts: float, spot: float, spec: InversePerpSpec, mc: MarginConfig) -> float:
    if contracts == 0 or spot <= 0:
        return 0.0
    notional_btc = abs(contracts) * spec.contract_size_usd / spot
    return notional_btc * mc.perp_mm_rate


@dataclass
class ShortLegRef:
    quote: OptionQuote
    contracts: float


def estimate_portfolio_mm(
    shorts: list[ShortLegRef],
    *,
    spot: float,
    perp_contracts: float = 0.0,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
) -> float:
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

    if tail and tail_contracts > 0:
        mm += _long_option_mm(tail, tail_contracts)

    return max(mm, 0.0)


def mm_headroom_btc(mc: MarginConfig, current_mm: float, regime: str = "normal") -> float:
    cap = mc.max_mm_pct_for(regime)
    return max(mc.equity_btc * cap - current_mm, 0.0)


def mm_utilization(current_mm: float, mc: MarginConfig, regime: str = "normal") -> float:
    if mc.equity_btc <= 0:
        return 1.0
    return current_mm / mc.equity_btc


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
        unit_mm = _tail_hedged_short_put_mm(
            quote, spot, 1.0, mc, trial, tail, available_tail_contracts,
        )
    else:
        unit_mm = _short_option_stress_mm(quote, spot, 1.0, mc, shorts=trial)
    if unit_mm <= 0:
        return 0.0

    target = mc.contracts_per_leg * iv_multiplier
    max_by_margin = headroom / unit_mm
    size = min(target, max_by_margin)
    if size < mc.min_contracts:
        return 0.0
    return size
