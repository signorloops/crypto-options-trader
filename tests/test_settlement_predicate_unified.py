"""结算谓词统一回归（审计 #8）。

三处 scanner（wheel_lifecycle / tail_engine lifecycle / backtest engine）
此前各写各的：wheel+engine 用 timestamp 规则（Deribit 08:00 UTC 交割），
tail 用 date-only `dte != 0`。decision_hour_utc ∈ [0,8) 时同一天会
「结算删除 wing、保留同到期 ITM short」——账本混合状态。
收口后三处都必须等价于 models.option_math.is_settled。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from models.option_math import expiry_timestamp_utc, is_settled


class IsSettledPredicateTest(unittest.TestCase):
    def test_accepts_timestamp_and_expiry_string_equivalently(self) -> None:
        """字符串（08:00 UTC fallback）与显式时间戳输入判定一致。"""
        expiry_str = "20260828"  # 周五
        ts = expiry_timestamp_utc(expiry_str)
        for decision in (
            datetime(2026, 8, 28, 7, 59, tzinfo=UTC),   # 交割前 1 分钟
            datetime(2026, 8, 28, 8, 0, tzinfo=UTC),    # 恰在交割时刻
            datetime(2026, 8, 28, 9, 0, tzinfo=UTC),    # 默认决策时刻
            datetime(2026, 8, 29, 0, 0, tzinfo=UTC),    # 次日
        ):
            self.assertEqual(
                is_settled(expiry_str, decision),
                is_settled(ts, decision),
                f"divergence at {decision}",
            )

    def test_boundary_semantics(self) -> None:
        """交割时刻到达即为已结算（>=）；早一分钟未结算。"""
        expiry = datetime(2026, 8, 28, 8, 0, tzinfo=UTC)
        self.assertTrue(is_settled(expiry, datetime(2026, 8, 28, 8, 0, tzinfo=UTC)))
        self.assertFalse(is_settled(expiry, datetime(2026, 8, 28, 7, 59, tzinfo=UTC)))

    def test_early_decision_hour_no_cross_scanner_divergence(self) -> None:
        """decision_hour < 8（schema 只校验非负）：当日 08:00 前，wing 与 short
        的「已结算」判定必须一致——都未结算。收口前 tail 的 date-only 规则
        会在 00:00 就判 settled，与 timestamp 规则分叉。"""
        expiry_str = "20260828"
        for hour in (0, 3, 7):
            decision = datetime(2026, 8, 28, hour, 0, tzinfo=UTC)
            # tail 侧（此前 dte != 0 → hour<8 时也判 settled）现在与 wheel/engine 一致
            self.assertFalse(
                is_settled(expiry_str, decision),
                f"hour={hour}: 交割前不应判已结算",
            )


class TailRollbackExcludesSettledTest(unittest.TestCase):
    def test_wings_excluding_settled_uses_timestamp_rule(self) -> None:
        """回滚排除规则与结算规则同源：当日到期 wing 在决策时刻 < 08:00 时
        不被排除（回滚可恢复它），>= 08:00 被排除（不复活已结算 wing）。"""
        import pandas as pd

        from strategy.tail_engine.lifecycle import _wings_excluding_settled

        quote = type("Q", (), {"expiry_str": "20260828"})()
        wings = {"P": (quote, 1.0)}
        date = pd.Timestamp("20260828")
        cfg = {"wheel": {"decision_hour_utc": 7}}  # 交割前决策
        self.assertEqual(_wings_excluding_settled(wings, date, cfg), wings)
        cfg_9 = {"wheel": {"decision_hour_utc": 9}}  # 交割后决策
        self.assertEqual(_wings_excluding_settled(wings, date, cfg_9), {})


if __name__ == "__main__":
    unittest.main()
