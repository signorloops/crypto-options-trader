"""
尾部期权选型与建仓

核心思路（用户）：
  - Wheel 在中间收租 → 溢价池
  - 用溢价买**远期 OTM Put** 作套保 → 压保证金、防尾部

Call vs Put 选型规则：
  1. 有卖 Put / 多 Perp / 卖 Covered Call → 买 **Put**（downside 尾 + 对冲卖 Put 保证金）
  2. 纯裸卖 Call 且无底层多头 → 买 **Call**（upside 尾，本系统极少出现）
  3. 默认 **Put**（BTC Wheel + Inverse Perp 标准形态）
"""

from __future__ import annotations

from dataclasses import dataclass

from models.symbols import OptionQuote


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


@dataclass
class PortfolioExposure:
    has_short_put: bool = False
    has_short_call: bool = False
    has_long_perp: bool = False
    perp_contracts: float = 0.0


def choose_tail_side(exp: PortfolioExposure) -> str | None:
    """
    决定买 Call 还是 Put 尾部。

    | 持仓状态              | 尾部   | 原因                          |
    |-----------------------|--------|-------------------------------|
    | 卖 Put（含 Wheel CSP） | Put    | 对冲下行尾；长 Put 压卖 Put 保证金 |
    | 多 Perp               | Put    | 对冲 Perp 暴跌                  |
    | Perp + 卖 Call        | Put    | 上行被 Call 封顶，下行仍要保护   |
    | 纯裸卖 Call、无 Perp  | Call   | 对冲无限上行（本系统少见）       |
    | 空仓、无卖单           | None   | 不买尾部                        |
    """
    if exp.has_short_put or exp.has_long_perp:
        return "P"
    if exp.has_short_call and not exp.has_long_perp:
        return "C"
    if exp.has_short_call and exp.has_long_perp:
        # Covered Call：底层有多头，尾部仍优先 Put（防崩盘）
        return "P"
    return None


def pick_tail_leg(
    quotes: list[OptionQuote],
    option_type: str,
    far_dte: int,
    target_delta: float,
) -> OptionQuote | None:
    pool = [q for q in quotes if q.option_type == option_type]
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
) -> tuple[bool, str]:
    side = choose_tail_side(exp)
    if not cfg.enabled or side is None:
        return False, "无敞口需套保"

    dte = current_tail_dte if current_tail_dte is not None else (current_tail.dte if current_tail else None)
    if current_tail and dte is not None and dte >= cfg.rollover_dte:
        if not (cfg.force_hedge_on_short_put and exp.has_short_put and current_tail.option_type != "P"):
            return False, f"尾部未到期 (DTE={dte})"

    if exp.has_short_put and cfg.force_hedge_on_short_put:
        return True, "卖 Put 持仓：建/滚远期 Put 套保压保证金"

    if premium_balance < cfg.min_premium_btc:
        return False, f"溢价池 {premium_balance:.4f} < 门槛 {cfg.min_premium_btc}"

    return True, "溢价池达标，拨款买尾部"


def estimate_tail_cost(quote: OptionQuote) -> float:
    """用 mark 或 mid 估算买入成本（BTC）。"""
    return quote.mark_price or quote.mid_price or 0.0
