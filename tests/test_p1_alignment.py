"""P1 回归：口径对齐（余下三项）。

PMSemanticsTest.test_simulate_portfolio_prefers_full_maintenance_margin 已删除：
它是 tests/test_deribit_execution.py::test_simulate_portfolio_uses_target_contract_and_projected_margin
的严格子集（同一 P1-12 语义，后者额外校验 simulated_positions / add_positions wiring）。
"""

from __future__ import annotations

import unittest

from conftest import make_rebalancer

from deribit.portfolio_margin import portfolio_mm_btc
from models.margin import MarginConfig, mm_headroom_btc, mm_utilization
from models.perp import InversePerpSpec
from strategy.tail import TailConfig


class PMSemanticsTest(unittest.TestCase):
    """P1-12 的子集用例已并入 test_deribit_execution（wiring 版）；本类保留 P1-14。"""

    def test_pm_divergence_tolerance_wired(self) -> None:
        # P1-14：偏差超 tolerance 时取保守上界
        class DivergentRest:
            def private_get(self, method, params):
                return {"maintenance_margin": 10.0}  # 远超本地模型

        mc = MarginConfig(pm_divergence_tolerance=0.10)
        mm, source = portfolio_mm_btc(
            [],
            {"BTC-260101-90000-P": -1.0},
            spot=100_000,
            mc=mc,
            rest=DivergentRest(),
            spec=InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC"),
        )
        self.assertEqual(source, "pm_divergence_conservative")
        self.assertEqual(mm, 10.0)


class DynamicEquityTest(unittest.TestCase):
    def test_mm_headroom_uses_dynamic_equity_when_set(self) -> None:
        # P1-13：回测亏损路径下 sizing 应按当日 NAV 而非静态初始权益
        mc = MarginConfig(equity_btc=1.0, dynamic_equity_btc=0.5, max_mm_pct_calm=0.10)
        self.assertAlmostEqual(mm_headroom_btc(mc, 0.0), 0.05)
        self.assertAlmostEqual(mm_utilization(0.05, mc), 0.10)

    def test_mm_headroom_falls_back_to_static_equity(self) -> None:
        mc = MarginConfig(equity_btc=1.0, max_mm_pct_calm=0.10)
        self.assertAlmostEqual(mm_headroom_btc(mc, 0.0), 0.10)


class TailConfigKeysTest(unittest.TestCase):
    def test_roll_keys_present(self) -> None:
        # P1-16：TailConfig 必须带 roll 两键，_roll_expiring_wing 不再绕过
        cfg = TailConfig()
        self.assertTrue(hasattr(cfg, "roll_max_spread_pct"))
        self.assertTrue(hasattr(cfg, "rollover_expensive_mult"))
        self.assertEqual(cfg.roll_max_spread_pct, 0.12)
        self.assertEqual(cfg.rollover_expensive_mult, 2.5)


class ReduceOnlyMarginGateTest(unittest.TestCase):
    def _gate_target(self, *, target: dict[str, float], current: dict[str, float]) -> bool:
        from deribit.perp import PerpExecutor
        from run_trade.margin_gate import _projected_margin_allowed

        class FakeRestPM:
            def private_get(self, method, params):
                if method == "private/simulate_portfolio":
                    return {"maintenance_margin": 0.50}  # 超 10% 上限
                return {}

        rebalancer = make_rebalancer(FakeRestPM())
        perp = PerpExecutor.__new__(PerpExecutor)
        perp.spec = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
        summary = {"equity": 1.0, "maintenance_margin": 0.60}
        cfg = {"margin": {"max_mm_pct_calm": 0.10}}
        return _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=rebalancer,
            perp=perp,
            summary=summary,
            target=target,
            current=current,
            regime="normal",
        )

    def test_reduce_only_rebalance_allowed_when_over_limit(self) -> None:
        # P1-12：净减仓调仓即使目标 MM 超上限也应放行
        # 目标把 -1.0 张减到 -0.2 张（净减仓）
        allowed = self._gate_target(
            target={"BTC-260101-90000-P": -0.2}, current={"BTC-260101-90000-P": -1.0},
        )
        self.assertTrue(allowed, "净减仓调仓即使超 new_risk 上限也应放行")

    def test_risk_increasing_rebalance_blocked_when_over_limit(self) -> None:
        # 目标从 -0.2 加到 -1.0（加风险）
        allowed = self._gate_target(
            target={"BTC-260101-90000-P": -1.0}, current={"BTC-260101-90000-P": -0.2},
        )
        self.assertFalse(allowed, "加风险调仓超上限应被拒")


if __name__ == "__main__":
    unittest.main()
