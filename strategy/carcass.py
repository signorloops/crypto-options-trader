"""捡尸体子模式：高 IV + 薄盘口。"""

from __future__ import annotations

from models.symbols import OptionChainSnapshot, OptionQuote
from models.symbols import quote_spread_pct as _raw_spread
from strategy.iv_sizing import iv_percent


def quote_spread_pct(q: OptionQuote) -> float:
    # 缺簿视为最紧（0.0）：detect_carcass 不会因无盘口而误判为捡尸体。
    spread = _raw_spread(q)
    return 0.0 if spread is None else spread


def detect_carcass(
    snap: OptionChainSnapshot,
    spot: float,
    atm_iv: float | None,
    *,
    iv_min_pct: float = 100.0,
    spread_min_pct: float = 0.08,
) -> bool:
    """盘口薄 + ATM IV 极高 → 捡尸体模式。"""
    if iv_percent(atm_iv, default=0.0) < iv_min_pct:
        return False
    if not snap.quotes:
        return False
    near = sorted(
        [q for q in snap.quotes if q.option_type == "P" and q.dte <= 7],
        key=lambda q: abs(q.strike - spot),
    )
    if not near:
        return False
    return quote_spread_pct(near[0]) >= spread_min_pct


def carcass_min_premium(base_min: float, *, relax_factor: float = 0.5) -> float:
    return base_min * relax_factor
