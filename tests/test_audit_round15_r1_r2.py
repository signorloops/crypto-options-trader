"""第十五轮：修复 §0.12 残留 R1 / R2（现状能过、修完即红）。"""

from __future__ import annotations

import unittest

import pandas as pd

from backtest.engine import BacktestEngine
from backtest.metrics import _max_drawdown, build_performance_report
from backtest.walk_forward import _link_oos_equity
from models.instruments import PERP_COL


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


class EngineSettlementIdempotencyTest(unittest.TestCase):
    def test_target_past_expiry_does_not_resettle(self) -> None:
        """R2：target 跨到期日仍非零时，不得结算→重开→再结算累积 phantom payoff。
        引擎需 settled-set + 禁止对已到期/已结算合约 reopen。"""
        symbol = "BTC-260103-90000-P"
        dates = pd.date_range("2026-01-02", periods=3, freq="D")
        positions = pd.DataFrame(
            {symbol: [-1.0, -1.0, -1.0], PERP_COL: [0.0, 0.0, 0.0]},
            index=dates,
        )
        marks = pd.DataFrame({symbol: [0.01, 0.0, 0.0]}, index=dates)
        spot = pd.Series([100_000.0, 70_000.0, 70_000.0], index=dates)
        engine = BacktestEngine({
            "account": {"equity_btc": 1.0},
            "backtest": {
                "allow_delivery_price_proxy": True,
                "option_trade_fee_rate": 0.0,
                "option_delivery_rate": 0.0,
                "perp_trade_fee_bps": 0.0,
                "perp_funding_rate_8h": 0.0,
            },
        })
        result = engine.run(
            positions, marks, spot, delivery_prices={symbol: 70_000.0},
        )
        settle = result.events[result.events["event_type"] == "option_settlement"]
        self.assertEqual(len(settle), 1, "同一合约到期只应结算一次")
        # 到期后不得 reopen：该 symbol 最终仓位应为 0
        sym_events = result.events[result.events["instrument"] == symbol]
        self.assertAlmostEqual(float(sym_events.iloc[-1]["position_after"]), 0.0)


if __name__ == "__main__":
    unittest.main()
