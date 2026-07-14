"""Deribit 组合保证金：simulate_portfolio API + 离线回退。"""

from __future__ import annotations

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
            for key in ("projected_maintenance_margin", "maintenance_margin"):
                if result.get(key) is not None:
                    return float(result[key])
            portfolio = result.get("portfolio")
            if isinstance(portfolio, dict):
                for key in ("projected_maintenance_margin", "maintenance_margin"):
                    if portfolio.get(key) is not None:
                        return float(portfolio[key])
    except RuntimeError:
        return None
    return None


def portfolio_mm_btc(
    shorts: list[ShortLegRef],
    positions: dict[str, float],
    *,
    spot: float,
    tail: OptionQuote | None = None,
    tail_contracts: float = 0.0,
    spec: InversePerpSpec | None = None,
    mc: MarginConfig | None = None,
    rest: DeribitRest | None = None,
    currency: str = "BTC",
) -> tuple[float, str]:
    """返回 (mm_btc, source) source=deribit_api|span_lite。"""
    if rest and positions:
        api_mm = simulate_portfolio_mm(
            rest,
            currency,
            positions,
            spec=spec,
        )
        if api_mm is not None:
            return api_mm, "deribit_api"

    perp = positions.get(PERP_COL, 0.0)
    mm = estimate_portfolio_mm(
        shorts, spot=spot, perp_contracts=perp,
        tail=tail, tail_contracts=tail_contracts,
        spec=spec or get_perp_spec(PERP_INSTRUMENT), mc=mc,
    )
    return mm, "span_lite"
