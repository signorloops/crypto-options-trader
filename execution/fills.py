"""期权成交净现金流的唯一实现。

此前 run_trade/live_state._option_cashflow 与
execution/strategy_state.apply_fills_to_premium 各持一份手写公式且过滤条件
已分叉（空 instrument / PERP_COL 只有策略池侧排除）——两侧口径不一致正是
审计 C5 交叉校验要抓的不一致，收口到本模块（以更严的过滤为准）。
"""

from __future__ import annotations

import math

from models.instruments import PERP_COL

_VALID_FILL_ACTIONS = frozenset({"buy", "sell"})


def normalize_order_id(value: object) -> str:
    """只接受非空字符串或正整数。旧回包误存的 "None" / "null" 与缺号等同。"""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip().lower() not in {"none", "null"}:
        return value.strip()
    return ""


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def validate_fill_record(fill: object, index: int = 0) -> list[str]:
    """校验单条持久化的成交记录（审计 B-03）。

    拦截能通过 JSON 解析但在去重 / 现金流 / VWAP 计算中报错或记错方向的值：
    缺失或非法 action、非有限或非数值的 filled_amount / average_price / fee、
    缺失 instrument 或非法字段类型。
    """
    prefix = f"fills[{index}]"
    if not isinstance(fill, dict):
        return [f"{prefix} 应为 dict，实际 {type(fill).__name__}"]
    problems: list[str] = []
    instrument = fill.get("instrument")
    if not isinstance(instrument, str) or not instrument.strip():
        problems.append(f"{prefix}.instrument 必须为非空字符串")
    action = fill.get("action")
    if not isinstance(action, str) or action.lower() not in _VALID_FILL_ACTIONS:
        problems.append(f"{prefix}.action 必须为 buy / sell，实际 {action!r}")
    if "filled_amount" not in fill or not _is_finite_number(fill["filled_amount"]) or float(fill["filled_amount"]) < 0:
        problems.append(f"{prefix}.filled_amount 必须为非负有限数值，实际 {fill.get('filled_amount')!r}")
    if "average_price" not in fill or not _is_finite_number(fill["average_price"]) or float(fill["average_price"]) < 0:
        problems.append(f"{prefix}.average_price 必须为非负有限数值，实际 {fill.get('average_price')!r}")
    if "fee" in fill and fill["fee"] is not None and not _is_finite_number(fill["fee"]):
        problems.append(f"{prefix}.fee 必须为有限数值，实际 {fill['fee']!r}")
    oid = fill.get("order_id")
    if oid is not None and not isinstance(oid, str) and not normalize_order_id(oid):
        problems.append(f"{prefix}.order_id 必须为字符串或正整数，实际 {oid!r}")
    if "order_state" in fill and fill["order_state"] is not None and not isinstance(fill["order_state"], str):
        problems.append(f"{prefix}.order_state 必须为字符串，实际 {type(fill['order_state']).__name__}")
    if "reduce_only" in fill and fill["reduce_only"] is not None and not isinstance(fill["reduce_only"], bool):
        problems.append(f"{prefix}.reduce_only 必须为布尔值，实际 {type(fill['reduce_only']).__name__}")
    return problems


def option_fill_cashflow(fill: dict) -> float | None:
    """单笔期权成交的净现金流；非期权成交返回 None（调用方跳过）。

    净额 = 权利金方向 × 数量 × 均价 − 交易所手续费。
    永续（-PERPETUAL 后缀 / PERP_COL 合成列）与空 instrument 不属于期权成交。
    缺失或非法 action / 非有限数值显式抛 ValueError（审计 B-03），不得默认按卖出计正现金流。
    """
    instrument = fill.get("instrument", "")
    if not isinstance(instrument, str) or not instrument or instrument.endswith("-PERPETUAL") or instrument == PERP_COL:
        return None
    action = fill.get("action")
    if not isinstance(action, str) or action.lower() not in _VALID_FILL_ACTIONS:
        raise ValueError(f"期权成交缺少或非法方向 action={action!r}: {instrument}")
    if "filled_amount" not in fill:
        raise ValueError(f"期权成交缺少 filled_amount: {instrument}")
    if "average_price" not in fill:
        raise ValueError(f"期权成交缺少 average_price: {instrument}")
    raw_qty = fill["filled_amount"]
    raw_px = fill["average_price"]
    raw_fee = fill.get("fee", 0.0)
    if raw_fee is None:
        raw_fee = 0.0
    if not _is_finite_number(raw_qty) or float(raw_qty) < 0:
        raise ValueError(f"期权成交 filled_amount 非法: {raw_qty!r} ({instrument})")
    if not _is_finite_number(raw_px) or float(raw_px) < 0:
        raise ValueError(f"期权成交 average_price 非法: {raw_px!r} ({instrument})")
    if not _is_finite_number(raw_fee):
        raise ValueError(f"期权成交 fee 非法: {raw_fee!r} ({instrument})")
    signed = -1.0 if action.lower() == "buy" else 1.0
    gross = signed * float(raw_qty) * float(raw_px)
    fee = abs(float(raw_fee))
    return gross - fee
