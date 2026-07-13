"""捡尸体子模式：高 IV + 薄盘口。"""

from __future__ import annotations

from models.symbols import OptionChainSnapshot, OptionQuote


def _iv_pct(iv: float | None) -> float:
    if iv is None or iv <= 0:
        return 0.0
    return iv * 100.0 if iv < 5.0 else iv


def quote_spread_pct(q: OptionQuote) -> float:
    if q.bid_price and q.ask_price and q.bid_price > 0:
        mid = (q.bid_price + q.ask_price) / 2
        if mid > 0:
            return (q.ask_price - q.bid_price) / mid
    return 0.0


def detect_carcass(
    snap: OptionChainSnapshot,
    spot: float,
    atm_iv: float | None,
    *,
    iv_min_pct: float = 100.0,
    spread_min_pct: float = 0.08,
) -> bool:
    """盘口薄 + ATM IV 极高 → 捡尸体模式。"""
    if _iv_pct(atm_iv) < iv_min_pct:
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
