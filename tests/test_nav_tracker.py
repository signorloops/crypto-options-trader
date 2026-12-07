"""研究路径动态权益（硬伤审查 #9）。

P1-13 在 MarginConfig 上留了 ``dynamic_equity_btc``，注释写「由回测循环每日写入
当日 NAV」——但从未有任何代码写它：step3 定仓永远按静态 account.equity_btc，
亏损路径上仍满额开仓，与实盘（每轮读 API 实时 equity）行为分叉。

NavTracker 复用 BacktestEngine 的四个阶段与 step3 同步记账；本文件锁定：
1. step3 每日定仓所用权益 == step4 回放在同一天调仓前的 NAV（两遍同一套账）；
2. 定仓随权益线性缩放；
3. 调用顺序约束（mark_to_market / apply_target 必须交替）。
"""

from __future__ import annotations

import copy
import unittest

import pandas as pd

from accounting.ledger import EventType
from backtest.engine import NavTracker
from backtest.research.backtest import build_mark_matrix, run_wheel_backtest
from config.loader import load_config
from data.factors import build_factor_frame
from models.instruments import PERP_COL
from step1_data import generate_synthetic_option_chain
from strategy.tail_engine.orchestrator import propose_live_day, simulate_wheel_with_tail
from strategy.wheel import WheelState


def _cfg() -> dict:
    cfg = copy.deepcopy(load_config())
    cfg.setdefault("backtest", {})["allow_delivery_price_proxy"] = True
    return cfg


class NavTrackerConsistencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = _cfg()
        cls.close, cls.snapshots = generate_synthetic_option_chain(trading_days=60, seed=11)
        factors = build_factor_frame({"underlying_close": cls.close, "snapshots": cls.snapshots}, cls.cfg)
        cls.positions, cls.journal = simulate_wheel_with_tail(
            cls.snapshots, cls.close,
            factors["iv_rank"], factors["atm_iv"], factors["regime"], cls.cfg,
        )
        spot = cls.close.iloc[:, 0]
        opt_syms = [c for c in cls.positions.columns if c != PERP_COL and cls.positions[c].abs().sum() > 0]
        marks = build_mark_matrix(cls.snapshots, opt_syms, spot)
        cls.result = run_wheel_backtest(cls.positions, marks, spot, cls.cfg, snapshots=cls.snapshots)

    def test_fixture_actually_trades(self) -> None:
        self.assertGreater(len(self.positions.columns), 0, "合成样本应产生交易，否则一致性断言是空转")

    def test_sizing_equity_matches_step4_nav_before_rebalance(self) -> None:
        events = self.result.ledger.events
        replay = {
            e.date: float(e.metadata["nav_before_rebalance"])
            for e in events if e.event_type == EventType.NAV_SNAPSHOT
        }
        self.assertEqual(len(replay), len(self.journal))
        moved = False
        for row in self.journal:
            self.assertAlmostEqual(
                row["equity_btc"], replay[row["date"]], places=9,
                msg=f"{row['date']}: step3 定仓权益与 step4 调仓前 NAV 不一致",
            )
            moved = moved or abs(row["equity_btc"] - 1.0) > 1e-4
        self.assertTrue(moved, "NAV 从未偏离初始权益——动态权益没有生效")

    def test_static_mode_keeps_initial_equity(self) -> None:
        factors = build_factor_frame({"underlying_close": self.close, "snapshots": self.snapshots}, self.cfg)
        _pos, journal = simulate_wheel_with_tail(
            self.snapshots, self.close,
            factors["iv_rank"], factors["atm_iv"], factors["regime"], self.cfg,
            track_nav=False,
        )
        self.assertTrue(all(row["equity_btc"] == 1.0 for row in journal))


class SizingFollowsEquityTest(unittest.TestCase):
    def test_short_size_scales_with_sizing_equity(self) -> None:
        cfg = _cfg()
        close, snaps = generate_synthetic_option_chain(trading_days=5, seed=3)
        date, spot = close.index[-1], float(close.iloc[-1, 0])

        def short_qty(equity: float) -> float:
            day = propose_live_day(
                WheelState(), {}, snap=snaps[-1], spot=spot, iv_rank=0.9, atm_iv=0.6,
                regime="normal", cfg=cfg, date=date, sizing_equity_btc=equity,
            )
            return -sum(q for q in day.target_positions.values() if q < 0)

        full, half = short_qty(1.0), short_qty(0.5)
        self.assertGreater(full, 0.0)
        self.assertAlmostEqual(half / full, 0.5, delta=0.02)


class NavTrackerProtocolTest(unittest.TestCase):
    def test_calls_must_alternate(self) -> None:
        close, snaps = generate_synthetic_option_chain(trading_days=2, seed=1)
        tracker = NavTracker(_cfg(), raw_spot=close.iloc[:, 0], snapshots=snaps)
        with self.assertRaises(RuntimeError):
            tracker.apply_target({})
        nav = tracker.mark_to_market(close.index[0], snaps[0], float(close.iloc[0, 0]))
        self.assertEqual(nav, tracker.initial_equity_btc)
        with self.assertRaises(RuntimeError):
            tracker.mark_to_market(close.index[1], snaps[1], float(close.iloc[1, 0]))
        tracker.apply_target({})
        self.assertEqual(len(tracker.nav_history), 1)
        self.assertIsInstance(tracker.nav_history[0][0], pd.Timestamp)


if __name__ == "__main__":
    unittest.main()
