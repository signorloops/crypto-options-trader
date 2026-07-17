"""Wheel 卖单选合约：权利金门槛 + 日权/周期权 + 可成交过滤。"""

from __future__ import annotations

from models.symbols import OptionQuote, quote_spread_pct


def _premium(q: OptionQuote) -> float:
    """可成交卖价：优先 bid（卖方实际收到），否则回退 mark。"""
    if q.bid_price is not None and q.bid_price > 0:
        return float(q.bid_price)
    return q.mark


def _spread_ok(q: OptionQuote, max_spread_pct: float | None) -> bool:
    """新开短腿要求盘口足够紧；缺 bid/ask 时 fail-closed。"""
    if max_spread_pct is None:
        return True
    spread = quote_spread_pct(q)
    if spread is None:
        return False
    return spread <= max_spread_pct


def _target_delta(option_type: str, target_delta: float) -> float:
    return -abs(target_delta) if option_type == "P" else abs(target_delta)


def _delta_limited_pool(
    quotes: list[OptionQuote],
    max_delta: float,
) -> list[OptionQuote]:
    quoted = [quote for quote in quotes if quote.delta is not None]
    if not quoted:
        # fail-closed：无任何 delta 时不能放宽 max_delta，否则 premium / premium_only
        # 模式会 max(mark) 选到最深 ITM 腿——高 IV + 薄盘口（捡尸体）恰是最危险场景。
        return []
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


def _drop_near_expiry(
    quotes: list[OptionQuote],
    minimum_hours_to_expiry: float,
) -> list[OptionQuote]:
    """剔除距交割不足 cutoff 的合约（含已交割，hours_to_expiry <= 0）。

    已交割合约不是可交易标的；cutoff 之内开仓会立即进入交割窗口，
    交易所实际可持仓时间远小于策略假设的 DTE。
    """
    return [q for q in quotes if q.hours_to_expiry > minimum_hours_to_expiry]


def _pick_from_pool(
    sub: list[OptionQuote],
    option_type: str,
    *,
    mode: str,
    target_delta: float,
    min_premium_btc: float,
    max_delta: float,
    max_spread_pct: float | None = None,
) -> OptionQuote | None:
    if not sub:
        return None

    candidates = _delta_limited_pool(sub, max_delta)
    if not candidates:
        return None
    candidates = [q for q in candidates if _spread_ok(q, max_spread_pct)]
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
    minimum_hours_to_expiry: float = 0.0,
    max_spread_pct: float | None = None,
) -> OptionQuote | None:
    """指定目标 DTE（下跌分批卖 Put）。"""
    sub = _pool_by_dte(
        _drop_near_expiry(quotes, minimum_hours_to_expiry),
        option_type,
        target_dte=target_dte,
    )
    return _pick_from_pool(
        sub, option_type, mode=mode, target_delta=target_delta,
        min_premium_btc=min_premium_btc, max_delta=max_delta,
        max_spread_pct=max_spread_pct,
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
    minimum_hours_to_expiry: float = 0.0,
    max_spread_pct: float | None = None,
) -> OptionQuote | None:
    """
    选 Wheel 卖腿。

    tenor:
      daily  — DTE ≤ daily_max_dte，从最短到期试起
      weekly — 目标 weekly_dte（~7 天），不够则试 10D、14D

    minimum_hours_to_expiry: 开仓 cutoff，距交割不足该小时数的合约不可选
    （已交割合约 hours_to_expiry <= 0，恒被剔除）。
    max_spread_pct: 可选可成交过滤；超过价差或无盘口则跳过。
    """
    quotes = _drop_near_expiry(quotes, minimum_hours_to_expiry)
    if tenor == "daily":
        pool = [q for q in quotes if q.option_type == option_type and q.dte <= daily_max_dte]
        if not pool:
            return None
        for dte in sorted({q.dte for q in pool}):
            sub = [q for q in pool if q.dte == dte]
            hit = _pick_from_pool(
                sub, option_type, mode=mode, target_delta=target_delta,
                min_premium_btc=min_premium_btc, max_delta=max_delta,
                max_spread_pct=max_spread_pct,
            )
            if hit:
                return hit
        return None

    for target in (weekly_dte, weekly_dte + 3, weekly_dte + 7):
        sub = _pool_by_dte(quotes, option_type, target_dte=target)
        hit = _pick_from_pool(
            sub, option_type, mode=mode, target_delta=target_delta,
            min_premium_btc=min_premium_btc, max_delta=max_delta,
            max_spread_pct=max_spread_pct,
        )
        if hit:
            return hit
    return None
