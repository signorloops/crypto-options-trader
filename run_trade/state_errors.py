"""状态一致性相关的异常类型（复审 B1：紧急减仓通道只对「状态 / 收敛」类失败开放）。

背景：``run_strategy`` 在 ``_resolve_strategy_target`` 抛错时跑降风险通道
（``run_trade/emergency.py``）。修复前捕获 ``Exception``，把 propose 阶段的
行情 / 快照 / 交割价 / 策略内部异常也送进通道——一次瞬时 API 或数据故障，
在账户恰好超紧急线时会变成一次真实买回，而不是单纯失败。

现在把失败分成三类：

- ``StateConsistencyError``：本地状态不可用或与交易所对不上——账户有仓位但无本地
  状态（含 JSON 损坏）、本地状态内容非法（合法 JSON、字段损坏，复审 B-2）、本地记录
  的仓位 / committed strategy 与交易所不一致、partial 次日自动收敛失败（仓位无法
  表示 / 收敛结果仍不一致）、冷启动时交易所仓位无法表示（复审 B-1，与收敛同口径）。
  只有这一类进降风险通道。
- ``MarketDataUnavailable``：收敛需要的行情（实盘 cache / 当日快照 / spot）取不到。
  照旧拒绝按策略决策，但不进降风险通道。冷启动取快照 / spot 失败是普通异常，效果相同。
- 其余异常（propose 阶段的行情 / 快照 / 交割价 / 策略内部异常、落盘 IO 等）：照旧
  拒绝，不进降风险通道。

两者都是 ``RuntimeError`` 子类，旧的 ``except RuntimeError`` 调用方行为不变。
"""

from __future__ import annotations


class StateConsistencyError(RuntimeError):
    """本地状态 / committed strategy 与交易所仓位不一致，或自动收敛失败。"""


class MarketDataUnavailable(RuntimeError):
    """收敛所需的行情（实盘 cache / 当日快照 / spot）取不到。"""
