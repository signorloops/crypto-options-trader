"""Step 3 包门面。

run_step3 不再 module-level import：cli 顶部依赖 data.factors + 重研究
链路，import 包即拉起会拖累所有只想要 wheel/tail 核心的调用方。
（因子层已迁 data/，strategy→backtest 反向边消除，审计 #5。）
经 __getattr__ 延迟到首次属性访问，`from strategy.tail_engine import run_step3`
等既有写法不变。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from strategy.tail import TailConfig
from strategy.tail_engine.orchestrator import (
    latest_target_positions,
    propose_live_day,
    simulate_wheel_with_tail,
)
from strategy.wheel import WheelState

if TYPE_CHECKING:
    from strategy.tail_engine.cli import run_step3

__all__ = [
    "TailConfig",
    "WheelState",
    "latest_target_positions",
    "propose_live_day",
    "run_step3",
    "simulate_wheel_with_tail",
]

_EXPORTS = frozenset({"run_step3"})


def __getattr__(name: str):
    if name in _EXPORTS:
        from strategy.tail_engine.cli import run_step3

        return {"run_step3": run_step3}[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
