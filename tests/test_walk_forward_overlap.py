"""P0-5 回归：walk-forward OOS 重叠折不得重复复利同一交易日。"""

from __future__ import annotations

import unittest

import pandas as pd

from backtest.metrics import _cagr
from backtest.walk_forward import _link_oos_equity, iter_walk_forward_folds


def _fold_frame(dates, rets, spot_val=100_000.0):
    return pd.DataFrame(
        {"equity_btc": [1.0] * len(dates), "strategy_return": rets,
         "spot": [spot_val] * len(dates)},
        index=pd.DatetimeIndex(dates),
    )


class WalkForwardOverlapTest(unittest.TestCase):
    def test_overlapping_folds_compound_each_day_once(self) -> None:
        # train=2/test=2/step=1：折 B 与折 A 重叠 1 天（2026-01-03）
        dates_a = ["2026-01-02", "2026-01-03"]
        dates_b = ["2026-01-03", "2026-01-04"]
        a = _fold_frame(dates_a, [0.10, 0.10])
        b = _fold_frame(dates_b, [0.10, 0.10])

        linked = _link_oos_equity([a, b], initial=1.0)

        # 3 个唯一日期，每天 +10% 复利一次：1.1^3 = 1.331
        self.assertEqual(len(linked), 3)
        self.assertAlmostEqual(float(linked["equity_btc"].iloc[-1]), 1.1 ** 3, places=9)
        # 重叠日不得出现两行
        self.assertFalse(linked.index.duplicated().any())

    def test_gap_folds_cagr_uses_calendar_span(self) -> None:
        # 2 天数据间隔 30 天：按行数年化=365/1，按日历=365/30
        idx = pd.DatetimeIndex(["2026-01-01", "2026-01-31"])
        eq = pd.Series([1.0, 1.1], index=idx)
        cagr = _cagr(eq)
        expected = (1.1) ** (365.0 / 30) - 1.0
        self.assertAlmostEqual(cagr, expected, places=6)

    def test_contiguous_cagr_unchanged(self) -> None:
        # 连续日历（无空洞）：行数与日历等价，结果应与旧实现一致
        idx = pd.date_range("2026-01-01", periods=11, freq="D")
        eq = pd.Series([1.0 * (1.01) ** i for i in range(11)], index=idx)
        cagr = _cagr(eq)
        expected = (eq.iloc[-1] / eq.iloc[0]) ** (365.0 / 10) - 1.0
        self.assertAlmostEqual(cagr, expected, places=6)

    def test_usd_columns_recomputed_after_linking(self) -> None:
        dates_a = ["2026-01-02", "2026-01-03"]
        dates_b = ["2026-01-03", "2026-01-04"]
        a = _fold_frame(dates_a, [0.0, 0.0], spot_val=50_000.0)
        b = _fold_frame(dates_b, [0.0, 0.0], spot_val=60_000.0)
        linked = _link_oos_equity([a, b], initial=1.0)
        # equity_usd = equity_btc × spot 必须内部自洽（不再残留折内重置值）
        self.assertAlmostEqual(
            float(linked["equity_usd"].iloc[-1]),
            float(linked["equity_btc"].iloc[-1]) * float(linked["spot"].iloc[-1]),
        )

    def test_fold_generator_allows_step_override_but_linking_dedupes(self) -> None:
        idx = pd.date_range("2026-01-01", periods=10, freq="D")
        folds = list(iter_walk_forward_folds(idx, train_days=4, test_days=4, step_days=2))
        self.assertGreater(len(folds), 1)
        # 折间确有重叠（触发 P0-5 场景的入口）
        self.assertLess(folds[1].test_start, folds[0].test_end)


if __name__ == "__main__":
    unittest.main()
