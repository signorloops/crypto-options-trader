"""resolve_decision_snapshot 共享 resolver 回归（审计 #6/#10）。

run_trade/_snapshot_for_decision 与 simulate_wheel_with_tail 此前各自
维护一份逐行相同的 as-of 快照选择算法（P2-24 防前视），唯一差异是
失败分支：实盘 raise / 回测 continue。收口为一个函数 + on_missing 参数。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.tail_engine.orchestrator import _restamp_snapshot, resolve_decision_snapshot


def _snap(ts: datetime) -> OptionChainSnapshot:
    return OptionChainSnapshot(exchange="deribit", underlying="BTC", timestamp=ts, quotes=[])


class ResolveDecisionSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        # 两张历史快照（决策日之前），无当日快照
        self.prior = [
            _snap(datetime(2026, 8, 25, 8, 0, tzinfo=UTC)),
            _snap(datetime(2026, 8, 26, 8, 0, tzinfo=UTC)),
        ]

    def test_same_day_snapshot_preferred(self) -> None:
        today = _snap(datetime(2026, 8, 27, 8, 0, tzinfo=UTC))
        snap, ts = resolve_decision_snapshot(
            [*self.prior, today], "2026-08-27", 9,
        )
        self.assertIs(snap, today)          # 当日快照原样返回（不 restamp）
        self.assertEqual(ts, datetime(2026, 8, 27, 9, 0, tzinfo=UTC))

    def test_missing_day_uses_latest_prior_and_restamps(self) -> None:
        snap, ts = resolve_decision_snapshot(self.prior, "2026-08-27", 9)
        self.assertIsNot(snap, self.prior[0])
        self.assertIs(snap.raw, self.prior[-1].raw)       # 数据来自最近已发生快照
        self.assertEqual(snap.timestamp, ts)               # restamp 到决策时刻
        self.assertEqual(snap.timestamp, datetime(2026, 8, 27, 9, 0, tzinfo=UTC))

    def test_no_prior_skip_returns_none(self) -> None:
        future = [_snap(datetime(2026, 8, 30, 8, 0, tzinfo=UTC))]
        snap, ts = resolve_decision_snapshot(future, "2026-08-27", 9, on_missing="skip")
        self.assertIsNone(snap)                          # 回测：跳过该日
        self.assertEqual(ts, datetime(2026, 8, 27, 9, 0, tzinfo=UTC))

    def test_no_prior_raise_fail_closed(self) -> None:
        future = [_snap(datetime(2026, 8, 30, 8, 0, tzinfo=UTC))]
        with self.assertRaisesRegex(RuntimeError, "未来快照"):
            resolve_decision_snapshot(future, "2026-08-27", 9, on_missing="raise")

    def test_accepts_pd_timestamp_date(self) -> None:
        snap, _ = resolve_decision_snapshot(self.prior, pd.Timestamp("2026-08-27"), 9)
        self.assertIsNotNone(snap)


if __name__ == "__main__":
    unittest.main()


# ---- a4 restamp（审计 #17 重组拆入）----


class A4RestampTest(unittest.TestCase):
    def test_restamp_updates_hours_to_expiry(self) -> None:
        exp = datetime(2026, 7, 17, 8, 0, tzinfo=UTC)
        old_ts = datetime(2026, 7, 14, 9, 0, tzinfo=UTC)
        q = OptionQuote(
            "BTC-17JUL26-90000-P", "BTC", "20260717", 90_000, "P",
            mark_price=0.01, timestamp=old_ts, expiration_timestamp=exp,
        )
        snap = OptionChainSnapshot("test", "BTC", old_ts, [q])
        decision = datetime(2026, 7, 17, 9, 0, tzinfo=UTC)
        stamped = _restamp_snapshot(snap, decision)
        self.assertLess(stamped.quotes[0].hours_to_expiry, 0)
        self.assertEqual(stamped.timestamp, decision)
