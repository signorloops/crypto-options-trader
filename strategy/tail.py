"""
尾部期权选型与建仓

核心思路：
  - 短波动组合收租 → 溢价池
  - 用溢价买远期 OTM wing 套保 → 压保证金、防尾部
  - 双边 short 时 Put/Call wings 分别需要（不得只保一边）
"""

from __future__ import annotations

from dataclasses import dataclass

from models.symbols import OptionQuote, quote_spread_pct


@dataclass
class TailConfig:
    enabled: bool = True
    put_delta: float = 0.12
    call_delta: float = 0.12
    far_dte: int = 60
    rollover_dte: int = 14
    min_premium_btc: float = 0.005
    premium_pct_to_tail: float = 0.50
    force_hedge_on_short_put: bool = True
    max_entry_spread_pct: float | None = None
    # P1-16：_roll_expiring_wing 此前绕过 TailConfig 直读 raw dict 并带字面量
    # fallback，导致「yaml 改这两键无效、且同一模块两种取配置方式」。
    roll_max_spread_pct: float = 0.12
    rollover_expensive_mult: float = 2.5
    # 强制套保的最大透支额（BTC）：溢价池不足时，force_debit 可透支买保护，
    # 但不得超过此上限——「借钱买保护」必须有边界（设计审查 finding #2）。
    # 0.0 = 禁止透支（严格预算）；>0 允许有限透支。
    max_negative_premium_btc: float = 0.0


@dataclass
class PortfolioExposure:
    has_short_put: bool = False
    has_short_call: bool = False
    has_long_perp: bool = False
    perp_contracts: float = 0.0


def normalize_tail_sides(side: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if side is None:
        return ()
    if isinstance(side, str):
        return (side,)
    return tuple(side)


def choose_tail_side(exp: PortfolioExposure) -> str | tuple[str, ...] | None:
    """
    决定需要哪些方向的尾部 wing。

    | 持仓状态                    | 尾部      | 原因 |
    |-----------------------------|-----------|------|
    | 双边 short Put+Call         | Put+Call  | 两侧尾部均需匹配 |
    | 卖 Put / 多 Perp            | Put       | 下行尾 + 压卖 Put 保证金 |
    | 纯裸卖 Call（无 Perp）      | Call      | 对冲无限上行 |
    | Perp + 卖 Call（无 short Put）| Put      | Call 由 lot 覆盖时仍要保护下行 |
    | 空仓                        | None      | 不买尾部 |
    """
    if exp.has_short_put and exp.has_short_call:
        return ("P", "C")
    if exp.has_short_put or exp.has_long_perp:
        return "P"
    if exp.has_short_call:
        return "C"
    return None


def pick_tail_leg(
    quotes: list[OptionQuote],
    option_type: str,
    far_dte: int,
    target_delta: float,
    *,
    max_spread_pct: float | None = None,
) -> OptionQuote | None:
    pool = [q for q in quotes if q.option_type == option_type]
    if max_spread_pct is not None:
        filtered: list[OptionQuote] = []
        for q in pool:
            spread = quote_spread_pct(q)
            if spread is not None and spread <= max_spread_pct:
                filtered.append(q)
        pool = filtered
    if not pool:
        return None
    expiries = sorted({q.expiry_str for q in pool})
    dte_map = {e: next(q.dte for q in pool if q.expiry_str == e) for e in expiries}
    best_exp = min(expiries, key=lambda e: abs(dte_map[e] - far_dte))
    sub = [q for q in pool if q.expiry_str == best_exp and q.delta is not None]
    if not sub:
        sub = [q for q in pool if q.expiry_str == best_exp]
        return min(sub, key=lambda q: q.strike) if option_type == "P" else max(sub, key=lambda q: q.strike)
    td = -abs(target_delta) if option_type == "P" else abs(target_delta)
    return min(sub, key=lambda q: abs((q.delta or 0) - td))


def should_buy_tail(
    exp: PortfolioExposure,
    current_tail: OptionQuote | None,
    premium_balance: float,
    cfg: TailConfig,
    date_str: str,
    current_tail_dte: int | None = None,
    *,
    for_side: str | None = None,
    held_sides: tuple[str, ...] = (),
) -> tuple[bool, str]:
    sides = normalize_tail_sides(choose_tail_side(exp))
    if not cfg.enabled or not sides:
        return False, "无敞口需套保"

    if for_side is not None:
        if for_side not in sides:
            return False, f"当前敞口不需要 {for_side} wing"
        if for_side in held_sides:
            return False, f"已持有 {for_side} wing"

    dte = current_tail_dte if current_tail_dte is not None else (current_tail.dte if current_tail else None)
    if (
        current_tail
        and dte is not None
        and dte >= cfg.rollover_dte
        and for_side is None
        # 单槽兼容：已有 wing 方向仍覆盖所需时，可暂不滚
        and current_tail.option_type in sides
        and not (cfg.force_hedge_on_short_put and exp.has_short_put and current_tail.option_type != "P")
    ):
        return False, f"尾部未到期 (DTE={dte})"

    if exp.has_short_put and cfg.force_hedge_on_short_put and (for_side in (None, "P")):
        return True, "卖 Put 持仓：建/滚远期 Put 套保压保证金"

    if premium_balance < cfg.min_premium_btc:
        return False, f"溢价池 {premium_balance:.4f} < 门槛 {cfg.min_premium_btc}"

    return True, "溢价池达标，拨款买尾部"


def estimate_tail_cost(quote: OptionQuote) -> float:
    """可成交买价：优先 ask，否则 mark。"""
    if quote.ask_price is not None and quote.ask_price > 0:
        return float(quote.ask_price)
    return quote.mark
