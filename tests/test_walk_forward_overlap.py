"""P0-5 回归：walk-forward OOS 重叠折不得重复复利同一交易日。"""

from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime

import pandas as pd

from backtest.metrics import _cagr, _max_drawdown, build_performance_report
from backtest.walk_forward import _link_oos_equity, iter_walk_forward_folds
from config.loader import load_config
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.tail_engine.orchestrator import simulate_wheel_with_tail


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


class NoPriorSnapshotSkipsDecisionTest(unittest.TestCase):
    """P2-24：数据起点前无任何「已发生」快照时，该日不得用首张（未来）快照决策。"""

    def _run(self, *, new_risk_limit: float) -> tuple[pd.DataFrame, list[dict]]:
        cfg = copy.deepcopy(load_config())
        cfg["tail"]["enabled"] = False
        cfg["margin"]["max_mm_pct_calm"] = 1.0
        cfg["margin"]["new_risk_limit_calm"] = new_risk_limit
        cfg["margin"]["min_contracts"] = 0.1
        # 快照 2026-07-11 才首次出现；underlying_close 从 07-10 开始。
        snap_ts = datetime(2026, 7, 11, 9, 0, tzinfo=UTC)
        quote = OptionQuote(
            "BTC-260718-110000-C", "BTC", "20260718", 110_000, "C",
            mark_price=0.02, mark_iv=0.50, delta=0.25, index_price=100_000,
            bid_price=0.019, ask_price=0.021, timestamp=snap_ts,
        )
        snapshot = OptionChainSnapshot("test", "BTC", snap_ts, [quote])
        close = pd.DataFrame(
            {"BTC": [100_000.0, 100_000.0, 101_000.0]},
            index=pd.DatetimeIndex(["2026-07-10", "2026-07-11", "2026-07-12"]),
        )
        iv = pd.Series([0.8, 0.8, 0.8], index=close.index)
        return simulate_wheel_with_tail(
            [snapshot], close, iv, iv,
            pd.Series(["normal"] * 3, index=close.index), cfg,
        )

    def test_day_before_first_snapshot_makes_no_decision(self) -> None:
        # 07-10 早于首张快照：该日无任何已发生信息，不得用首张（未来）快照决策。
        # 旧实现 snapshots[0] 前视：07-10 就会开 short 腿 → journal 首行是 07-10。
        positions, journal = self._run(new_risk_limit=1.0)

        journal_dates = [row["date"] for row in journal]
        self.assertNotIn("2026-07-10", journal_dates, "无已发生快照的交易日不得出现在 journal")
        self.assertEqual(journal_dates[0], "2026-07-11")
        self.assertEqual(journal_dates, ["2026-07-11", "2026-07-12"])
        # 该日无动作、无持仓：直接不出现在决策索引里（无行即无持仓/无动作）
        self.assertNotIn(pd.Timestamp("2026-07-10"), positions.index)
        self.assertEqual(str(positions.index[0].date()), "2026-07-11")

    def test_skip_does_not_break_positions_frame_when_later_day_opens(self) -> None:
        # 跳过一天后 rows 数 < underlying_close 行数：positions 构建不得
        # ValueError，且后续正常日仍可开仓（07-11 起用已发生快照决策）。
        positions, _journal = self._run(new_risk_limit=1.0)

        self.assertFalse(positions.empty)
        self.assertEqual(
            list(positions.index),
            list(pd.DatetimeIndex(["2026-07-11", "2026-07-12"])),
        )
        # 07-11 iv_rank 0.8 ≥ 0.3 且快照已发生 → 全币账户应已开出备兑 short call
        short_col = "BTC-260718-110000-C"
        self.assertIn(short_col, positions.columns)
        self.assertLess(float(positions[short_col].iloc[0]), 0.0)


if __name__ == "__main__":
    unittest.main()


# ---- r15-R1 跨折复利（审计 #17 自 test_audit_r15_walkforward_settlement.py 拆入）----


class WalkForwardOosChainingTest(unittest.TestCase):
    def test_oos_equity_compounds_across_folds(self) -> None:
        """R1：各折 equity 从 initial 重置后不得直接 concat 当连续曲线。
        折边界 1.10→1.0 会被当成真实回撤，total_return 只取末折。
        修复：按 strategy_return 跨折复利链接后再算派生列。"""
        initial = 1.0
        fold1 = pd.DataFrame(
            {
                "equity_btc": [1.02, 1.05, 1.10],
                "strategy_return": [0.02, 0.0294117647, 0.0476190476],
                "cumulative_return": [0.02, 0.05, 0.10],
                "daily_pnl": [0.02, 0.03, 0.05],
                "cumulative_pnl": [0.02, 0.05, 0.10],
                "fold_id": 0,
            },
            index=pd.date_range("2026-01-01", periods=3, freq="D"),
        )
        fold2 = pd.DataFrame(
            {
                "equity_btc": [1.01, 1.03, 1.05],
                "strategy_return": [0.01, 0.0198019802, 0.0194174757],
                "cumulative_return": [0.01, 0.03, 0.05],
                "daily_pnl": [0.01, 0.02, 0.02],
                "cumulative_pnl": [0.01, 0.03, 0.05],
                "fold_id": 1,
            },
            index=pd.date_range("2026-02-01", periods=3, freq="D"),
        )

        # 旧路径：裸 concat → 假回撤 + 末折 total_return
        naive = pd.concat([fold1, fold2]).sort_index()
        self.assertLess(_max_drawdown(naive["equity_btc"]), -0.08)
        self.assertAlmostEqual(float(naive["cumulative_return"].iloc[-1]), 0.05)

        linked = _link_oos_equity([fold1, fold2], initial=initial)
        self.assertAlmostEqual(float(linked["equity_btc"].iloc[-1]), 1.155, places=5)
        self.assertAlmostEqual(float(linked["cumulative_return"].iloc[-1]), 0.155, places=5)
        self.assertGreaterEqual(_max_drawdown(linked["equity_btc"]), -1e-9)

        spot = pd.Series(100_000.0, index=linked.index)
        report = build_performance_report(
            linked, spot, initial_equity_btc=initial, data_source="synthetic",
        )
        self.assertAlmostEqual(report.total_return_btc, 0.155, places=5)
