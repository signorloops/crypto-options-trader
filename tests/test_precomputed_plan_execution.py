"""execute_rebalance 预计算 plan 直通（审计 #7）。

--execute 路径此前规划两次：run_strategy 先 plan_rebalance 供日志展示，
execute_rebalance 内部又重新规划（每遍都重新拉 account+positions+逐合约
ticker/instrument）——双倍行情延迟，且操作员审阅的 plan 与实际执行的
plan 来自两个不同时刻的盘口。收口后预计算 plan 直通执行。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from conftest import FakeDeribitRest, make_rebalancer


class PrecomputedPlanPassThroughTest(unittest.TestCase):
    def test_provided_plan_skips_internal_replan(self) -> None:
        """传入 plan 时不再调用 plan_rebalance（审计 #7 核心断言）。"""
        rebalancer = make_rebalancer(
            FakeDeribitRest(), dry_run=True, rebalance_threshold=0.0,
        )
        precomputed = rebalancer.plan_rebalance({"BTC-260101-100000-P": -1.0})
        with patch.object(
            rebalancer, "plan_rebalance", side_effect=AssertionError("不应重新规划"),
        ):
            result = rebalancer.execute_rebalance(
                {"BTC-260101-100000-P": -1.0}, plan=precomputed,
            )
        self.assertIs(result, precomputed)   # dry_run 分支原样返回传入的 plan

    def test_plan_none_keeps_legacy_behavior(self) -> None:
        """不传 plan 时保持旧行为（内部自行规划）。"""
        rebalancer = make_rebalancer(
            FakeDeribitRest(), dry_run=True, rebalance_threshold=0.0,
        )
        result = rebalancer.execute_rebalance({"BTC-260101-100000-P": -1.0})
        self.assertFalse(result.executed)
        self.assertIn("dry_run", result.messages[0])


if __name__ == "__main__":
    unittest.main()
