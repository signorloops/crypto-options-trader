"""实盘订单基础设施：订单生命周期、实盘状态持久化、策略态序列化、锁。

纯实盘执行层（审计 #1 收口）——paper 模拟（PaperBroker/Fill）已迁至
strategy/tail_engine/paper.py（其唯一生产消费者旁）。此前 execution/
__init__ re-export PaperBroker 使 import 任何 execution.* 子模块都拉起
risk→strategy 全图，实盘导入链膨胀且形成 strategy⇄execution 包级环。
"""

from execution.live_state import LiveExecutionState, positions_match
from execution.orders import wait_for_order_fill

__all__ = [
    "LiveExecutionState",
    "positions_match",
    "wait_for_order_fill",
]
