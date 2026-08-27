"""期权与永续共用的限价生成原语（审计 duplication finding 3）。

此前 deribit/executor.py（期权）与 deribit/perp.py（永续）各持一份逐字符相同的
方向感知取整（buy 向上 / sell 向下），perp 侧注释自认与 OptionsRebalancer 一致；
但行为已分叉：期权侧有 tick 分档（tick_size_steps）+「按最终限价重选档直到
收敛」的自洽循环（防 Deribit 10043 price_wrong_tick 拒单，审计 D2），perp 侧
完全单趟无分档。本模块以期权侧为基准统一两者，perp 经参数降级为不分档路径。

契约（勿改，测试钉死具体数字）：
- round_to_tick: buy 向上 / sell 向下取整，1e-12 容差吸收网格上的浮点残渣
  （恰在网格上的价格不得因方向再抬/压一档），输出下限为一档、恒在网格上。
- build_limit_price: 选档基准必须是最终限价而非参考价（offset 可把限价推过
  档边界；用参考价的细 tick 取整跨档价会得到非 grid 价被拒单），自洽重选档
  至稳定（档随价格单调，≤2 次收敛）。
"""

from __future__ import annotations

import math

# tick 缺省值：期权（BTC inverse option）0.0005；永续 0.5
DEFAULT_OPTION_TICK = 0.0005
DEFAULT_PERP_TICK = 0.5


def select_tick(info: dict, price: float, *, default_tick: float = DEFAULT_OPTION_TICK) -> float:
    """按价格选 tick 分档（高价档 tick 更粗），缺 tick_size_steps 时返回基础 tick。

    Deribit 期权 tick 分档：base tick_size 之下有 tick_size_steps
    （above_price → tick_size），价格 >= above_price 落入更粗档。above_price
    缺失视为 inf 门槛（该档永不触发）。
    """
    tick = float(info.get("tick_size", default_tick))
    for step in info.get("tick_size_steps", []) or []:
        if price >= float(step.get("above_price", float("inf"))):
            tick = float(step.get("tick_size", tick))
    return tick


def round_to_tick(price: float, tick: float, action: str) -> float:
    """方向感知 tick 取整：buy 向上取整（积极跨价确保成交）、sell 向下取整。

    1e-12 容差吸收「已在网格上」的浮点残渣（如 0.0120/0.0005），防止 buy 被
    再抬一档、sell 被再压一档；输出 max(rounded*tick, tick) 下限保护非正/极小
    价（抬到一档，Deribit 拒单保护）。tick<=0 视为无网格，原样返回。
    """
    if tick <= 0:
        return price
    units = price / tick
    rounded = math.ceil(units - 1e-12) if action == "buy" else math.floor(units + 1e-12)
    return max(rounded * tick, tick)


def build_limit_price(
    *,
    action: str,
    ref: float,
    offset_pct: float,
    info: dict,
    default_tick: float = DEFAULT_OPTION_TICK,
) -> float:
    """参考价 ×(1±offset) 后按最终限价重选档 + tick 对齐（自洽循环，审计 D2）。

    参考价由调用方选择（期权：ask/bid-or-mid；永续：ask/bid-or-mark/index），
    本函数只负责偏移 + 选档 + 取整 + 自洽收敛：取整后的限价可能落入新档，
    用 limit_price 重选档再取整至稳定（档随价格单调，≤2 次收敛）。

    perp 不分档：info 不含 tick_size_steps 时 select_tick 恒返回基础 tick，
    与单趟取整等价——perp 传 default_tick=DEFAULT_PERP_TICK 即可复用。
    """
    raw_price = ref * (1 + offset_pct) if action == "buy" else ref * (1 - offset_pct)
    tick = select_tick(info, raw_price, default_tick=default_tick)
    limit_price = round_to_tick(raw_price, tick, action)
    # 自洽：取整后的限价可能落入新档；用 limit_price 重选档再取整至稳定
    # （档随价格单调，≤2 次收敛）。
    for _ in range(2):
        tick_next = select_tick(info, limit_price, default_tick=default_tick)
        if abs(tick_next - tick) < 1e-15:
            break
        tick = tick_next
        limit_price = round_to_tick(raw_price, tick, action)
    return limit_price
