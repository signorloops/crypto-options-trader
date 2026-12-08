"""Deribit 组合保证金：simulate_portfolio API + 离线回退。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from models.instruments import PERP_COL
from models.margin import MarginConfig, ShortLegRef, estimate_portfolio_mm
from models.perp import PERP_INSTRUMENT, InversePerpSpec, get_perp_spec, usd_size_from_contracts
from models.symbols import OptionQuote

if TYPE_CHECKING:
    from deribit.rest import DeribitRest


def positions_to_deribit(
    positions: dict[str, float],
    *,
    spec: InversePerpSpec | None = None,
) -> dict[str, float]:
    """Convert internal contract quantities to Deribit simulation units."""
    spec = spec or get_perp_spec(PERP_INSTRUMENT)
    out: dict[str, float] = {}
    for sym, qty in positions.items():
        if abs(qty) < 1e-9:
            continue
        if sym == PERP_COL:
            out[spec.symbol] = usd_size_from_contracts(qty, spec)
        else:
            out[sym] = qty
    return out


def simulate_portfolio_mm(
    rest: DeribitRest,
    currency: str,
    positions: dict[str, float],
    *,
    spec: InversePerpSpec | None = None,
) -> float | None:
    """Return projected maintenance margin for a target portfolio."""
    simulated_positions = positions_to_deribit(positions, spec=spec)
    if not simulated_positions:
        return 0.0
    try:
        result = rest.private_get(
            "private/simulate_portfolio",
            {
                "currency": currency,
                # add_positions=False：模拟目标组合自身的 MM，而非叠加到当前实际持仓。
                # 默认 true 会把 simulated_positions 加到现有仓位上算 MM，导致实盘 MM 高估、误拦合法调仓。
                "add_positions": False,
                "simulated_positions": simulated_positions,
            },
        )
        if isinstance(result, dict):
            # Deribit 语义：projected_maintenance_margin 剔除最近到期合约，
            # maintenance_margin 是全组合当前 MM。日权/到期前夜的组合用 projected
            # 会系统性低估保证金（审计 P1-12），必须优先取全组合字段。
            for key in ("maintenance_margin", "projected_maintenance_margin"):
                if result.get(key) is not None:
                    return float(result[key])
            portfolio = result.get("portfolio")
            if isinstance(portfolio, dict):
                for key in ("maintenance_margin", "projected_maintenance_margin"):
                    if portfolio.get(key) is not None:
                        return float(portfolio[key])
    except RuntimeError:
        return None
    return None


@dataclass(frozen=True)
class PortfolioRisk:
    """目标组合的两类风险数字——量纲不同，分别校验，绝不互相替代。

    stress_btc：本地持有期崩盘情景下的压力损失（ADR D-6），对应风险预算
      new_risk_limit_* / emergency_reduce_limit。
    exchange_mm_btc：Deribit simulate_portfolio 的维持保证金，对应保证金可行性
      exchange_mm_limit；None = API 不可用。

    硬伤审查 #1：旧 portfolio_mm_btc 把两者按「|api−local|/max > 容差取 max」
    合成一个数——压力损失通常是交易所 MM 的数倍，分歧恒超容差，交易所数字实际
    从未参与决策，而合成值再与 new_risk 比较，语义也错了。
    """

    stress_btc: float
    exchange_mm_btc: float | None


def portfolio_risk_btc(
    shorts: list[ShortLegRef],
    positions: dict[str, float],
    *,
    spot: float,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    extra_longs: list[tuple[OptionQuote, float]] | None = None,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
    rest: DeribitRest | None = None,
    currency: str = "BTC",
) -> PortfolioRisk:
    """本地压力损失 + （rest 可用时）交易所维持保证金。"""
    mc = mc or MarginConfig()
    spec = spec or get_perp_spec(PERP_INSTRUMENT)
    stress = estimate_portfolio_mm(
        shorts, spot=spot, perp_contracts=positions.get(PERP_COL, 0.0),
        tail=tail, tail_contracts=tail_contracts, extra_longs=extra_longs,
        spec=spec, mc=mc,
    ) if spot > 0 else 0.0
    exchange = simulate_portfolio_mm(rest, currency, positions, spec=spec) if rest is not None else None
    return PortfolioRisk(stress_btc=stress, exchange_mm_btc=exchange)
