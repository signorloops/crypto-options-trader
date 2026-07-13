"""Wheel 卖单选合约：权利金门槛 + 日权/周期权。"""

from __future__ import annotations

from models.symbols import OptionQuote


def _premium(q: OptionQuote) -> float:
    return q.mark_price or q.mid_price or 0.0


def _target_delta(option_type: str, target_delta: float) -> float:
    return -abs(target_delta) if option_type == "P" else abs(target_delta)


def _delta_limited_pool(
    quotes: list[OptionQuote],
    max_delta: float,
) -> list[OptionQuote]:
    quoted = [quote for quote in quotes if quote.delta is not None]
    if not quoted:
        return quotes
    return [quote for quote in quoted if abs(quote.delta or 0.0) <= abs(max_delta)]


def _closest_delta(
    quotes: list[OptionQuote],
    option_type: str,
    target_delta: float,
) -> OptionQuote | None:
    scored = [quote for quote in quotes if quote.delta is not None]
    if not scored:
        return None
    target = _target_delta(option_type, target_delta)
    return min(scored, key=lambda quote: abs((quote.delta or 0.0) - target))


def _pool_by_dte(
    quotes: list[OptionQuote],
    option_type: str,
    *,
    target_dte: int | None = None,
    max_dte: int | None = None,
) -> list[OptionQuote]:
    pool = [q for q in quotes if q.option_type == option_type]
    if not pool:
        return []

    if max_dte is not None:
        pool = [q for q in pool if q.dte <= max_dte]
        if not pool:
            return []
        min_dte = min(q.dte for q in pool)
        return [q for q in pool if q.dte == min_dte]

    if target_dte is not None:
        expiries = sorted({q.expiry_str for q in pool})
        dte_map = {e: next(q.dte for q in pool if q.expiry_str == e) for e in expiries}
        best_exp = min(expiries, key=lambda e: abs(dte_map[e] - target_dte))
        return [q for q in pool if q.expiry_str == best_exp]

    return pool


def _pick_from_pool(
    sub: list[OptionQuote],
    option_type: str,
    *,
    mode: str,
    target_delta: float,
    min_premium_btc: float,
    max_delta: float,
) -> OptionQuote | None:
    if not sub:
        return None

    candidates = _delta_limited_pool(sub, max_delta)
    if not candidates:
        return None

    if mode == "delta":
        return _closest_delta(candidates, option_type, target_delta)

    rich = [q for q in candidates if _premium(q) >= min_premium_btc]
    if not rich:
        return None

    if mode == "premium_only":
        return max(rich, key=_premium)

    return _closest_delta(rich, option_type, target_delta) or max(rich, key=_premium)


def pick_sell_leg_at_dte(
    quotes: list[OptionQuote],
    option_type: str,
    target_dte: int,
    *,
    mode: str = "premium",
    target_delta: float = 0.25,
    min_premium_btc: float = 0.01,
    max_delta: float = 0.35,
) -> OptionQuote | None:
    """指定目标 DTE（下跌分批卖 Put）。"""
    sub = _pool_by_dte(quotes, option_type, target_dte=target_dte)
    return _pick_from_pool(
        sub, option_type, mode=mode, target_delta=target_delta,
        min_premium_btc=min_premium_btc, max_delta=max_delta,
    )


def pick_sell_leg(
    quotes: list[OptionQuote],
    option_type: str,
    *,
    tenor: str = "weekly",
    weekly_dte: int = 7,
    daily_max_dte: int = 3,
    mode: str = "premium",
    target_delta: float = 0.25,
    min_premium_btc: float = 0.01,
    max_delta: float = 0.35,
) -> OptionQuote | None:
    """
    选 Wheel 卖腿。

    tenor:
      daily  — DTE ≤ daily_max_dte，从最短到期试起
      weekly — 目标 weekly_dte（~7 天），不够则试 10D、14D
    """
    if tenor == "daily":
        pool = [q for q in quotes if q.option_type == option_type and q.dte <= daily_max_dte]
        if not pool:
            return None
        for dte in sorted({q.dte for q in pool}):
            sub = [q for q in pool if q.dte == dte]
            hit = _pick_from_pool(
                sub, option_type, mode=mode, target_delta=target_delta,
                min_premium_btc=min_premium_btc, max_delta=max_delta,
            )
            if hit:
                return hit
        return None

    for target in (weekly_dte, weekly_dte + 3, weekly_dte + 7):
        sub = _pool_by_dte(quotes, option_type, target_dte=target)
        hit = _pick_from_pool(
            sub, option_type, mode=mode, target_delta=target_delta,
            min_premium_btc=min_premium_btc, max_delta=max_delta,
        )
        if hit:
            return hit
    return None


def pick_near_leg(
    quotes: list[OptionQuote],
    option_type: str,
    near_dte: int,
    target_delta: float,
    min_premium_btc: float = 0.0,
    mode: str = "delta",
    max_delta: float = 0.35,
    tenor: str = "weekly",
) -> OptionQuote | None:
    return pick_sell_leg(
        quotes, option_type,
        tenor=tenor,
        weekly_dte=near_dte,
        mode=mode,
        target_delta=target_delta,
        min_premium_btc=min_premium_btc,
        max_delta=max_delta,
    )
