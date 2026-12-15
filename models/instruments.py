"""Internal instrument identifiers and integer-step quantity helpers shared across strategy and execution."""

from __future__ import annotations

import math

PERP_COL = "__PERP_CONTRACTS__"

# 数量与档位比较的浮点容差：吸收 IEEE-754 减法残差（例如 -0.2 - (-0.3) = 0.09999999999999998）。
QTY_EPS = 1e-9


def delta_in_steps(delta: float, step: float) -> int:
    """将差额换算为整数档数（审计 B-04）。

    以 1e-9 档容差吸收 IEEE-754 浮点残差（如 0.3 - 0.2 = 0.09999999999999998 计为 1 档，
    而非被 < 0.1 跳过一整档）；小于 1e-9 的零差额恒为 0 档。
    """
    mag = abs(float(delta))
    if mag <= QTY_EPS:
        return 0
    step_val = float(step)
    if step_val <= 0.0:
        return 1
    return max(math.floor(mag / step_val + QTY_EPS), 0)


def reaches_threshold(delta: float, threshold: float) -> bool:
    """差额是否达到「触发调仓 / 对账判失配」阈值（审计 B-04 + 复审 R11）。

    明确区分三个层级（保留绝对数值容差 ``QTY_EPS = 1e-9``）：
    - ``abs(delta) <= QTY_EPS``（如完全相等或 ``1e-10`` 浮点噪声）：恒判匹配 / 不触发；
    - ``threshold > 0``：按整数档比较（``delta_in_steps(delta, threshold) >= 1``），
      吸收 ``0.09999999999999998`` 等 IEEE-754 残差而不跳过一整档；
    - ``threshold <= 0``（含配置允许的 ``0``）：``abs(delta) > QTY_EPS`` 的非零残差判失配 / 触发调仓规划，
      但最终是否实际产出订单仍取决于按合约步长向下量化后是否达到交易所 ``min_trade_amount``（及名义门槛）。
    """
    mag = abs(float(delta))
    if mag <= QTY_EPS:
        return False
    if float(threshold) <= 0.0:
        return True
    return delta_in_steps(mag, threshold) >= 1


def quantize_down_to_step(amount: float, step: float) -> float:
    """向步长网格向下取整（1e-9 档容差吸收浮点残渣）。"""
    step_val = float(step)
    if step_val <= 0.0:
        return float(amount)
    if float(amount) <= 0.0:
        return 0.0
    steps = max(math.floor(float(amount) / step_val + QTY_EPS), 0)
    return float(steps * step_val)
