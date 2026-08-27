"""期权与永续共用的订单元数据原语：对账 label 与反转/减仓切分树。

此前 deribit/executor.py（期权）与 deribit/perp.py（永续）各持一份 sha256
label 拼接与「cur*target<0 → 先平旧仓再开新仓 / 减仓 / 开仓」切分逻辑，
executor._order_slices 与 PerpExecutor.plan_contracts 手工展开同一步骤列表。
本模块收口两份实现；两个执行器各自只做视图适配（期权产出 OrderPlan，
永续产出 steps dict）。
"""

from __future__ import annotations

import hashlib

# make_order_label 契约（勿改）：
# digest = sha256(payload)[:16]（16 位 hex）、label = f"{prefix}-{digest}"[:64]。
# label 是 TransientError 对账唯一关联键——execution/orders.py
# reconcile_after_transient 提交侧瞬时错误后按 label 匹配挂单取消（「成交或
# 取消」契约），逐字节改变拼接格式会让存量挂单/在途轮次的 label 失配，
# 孤儿单无法回收。
LABEL_DIGEST_HEX_CHARS = 16
LABEL_MAX_LEN = 64


def make_order_label(prefix: str, payload_fields: list[str] | tuple[str, ...]) -> str:
    """确定性订单 label：sha256("|".join(fields))[:16]，prefix 拼接后截断 64。

    prefix 先截 24 位（与 OptionsRebalancer.order_label_prefix 的构造截断一致），
    payload_fields 按调用方给定的顺序以 "|" 连接；数值字段由调用方负责先格式化
    （如 f"{amount:.8f}"）——本函数不做二次格式化，保证契约只由一处拼装。
    """
    payload = "|".join(payload_fields)
    digest = hashlib.sha256(payload.encode()).hexdigest()[:LABEL_DIGEST_HEX_CHARS]
    return f"{str(prefix)[:24]}-{digest}"[:LABEL_MAX_LEN]


# 切分标签：与既有消息文案逐字一致（测试 pin「平旧仓/开新仓/减仓/开仓/加仓」）
TAG_CLOSE_OLD = "平旧仓"
TAG_OPEN_NEW = "开新仓"
TAG_REDUCE = "减仓"
TAG_OPEN = "开仓/加仓"


def slices(current: float, target: float, min_delta: float) -> list[tuple[str, float, bool, str]]:
    """持仓 current → target 的订单切分：[(action, amount, reduce_only, tag), ...]。

    切分树（两个执行器共享，先平后开保证反转不触发交易所自成交/保证金穿透）：
    - current 与 target 异号且均非零 → 先平旧仓（reduce_only）再开新仓；
    - |target| < |current| → 单腿减仓（reduce_only）；
    - 其余 → 单腿开仓/加仓（非 reduce_only）。

    min_delta 为数量网格门槛（期权=调仓阈值，永续=1.0 张）：delta 绝对值不足时
    返回空列表（= 无需调仓），由调用方决定语义。
    """
    delta = target - current
    if abs(delta) < min_delta:
        return []
    if current != 0 and target != 0 and current * target < 0:
        return [
            ("buy" if current < 0 else "sell", abs(current), True, TAG_CLOSE_OLD),
            ("buy" if target > 0 else "sell", abs(target), False, TAG_OPEN_NEW),
        ]
    if abs(target) < abs(current):
        return [("buy" if delta > 0 else "sell", abs(delta), True, TAG_REDUCE)]
    return [("buy" if delta > 0 else "sell", abs(delta), False, TAG_OPEN)]
