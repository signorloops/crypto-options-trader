"""默认运行点端到端（硬伤审查 #2）。

审查发现：全部 ~1000 个测试里，凡是涉及开仓的用例都把风险预算覆盖成 1.0 或
更高（``new_risk_limit_calm=1.0`` / ``max_mm_pct_calm=1.0``）——没有一个测试
在 ``config/default.yaml`` 的出厂参数下跑策略。于是「默认配置 90 天 0 笔交易」
（硬伤 #1）在绿灯测试套件下存在了很久。

本文件**不覆盖任何策略/风控参数**，只用 ``load_config()`` 的出厂值，在多组
合成路径上断言：
1. 策略确实会交易（卖出短腿、买入尾部保护）；
2. 风控不变量成立：每日压力损失不超过紧急减仓线；
3. step3 定仓权益与 step4 回放 NAV 同源（NavTracker 已在 test_nav_tracker 锁定，
   此处只校验默认配置下动态权益确实生效）。
"""

from __future__ import annotations

import copy
import unittest

from config.loader import load_config
from data.factors import build_factor_frame
from models.instruments import PERP_COL
from models.margin import margin_config_from_dict
from step1_data import generate_synthetic_option_chain
from strategy.tail_engine.orchestrator import simulate_wheel_with_tail

SEEDS = (42, 7, 2026)


class DefaultOperatingPointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = copy.deepcopy(load_config())  # 出厂参数，不做任何覆盖
        cls.runs = []
        for seed in SEEDS:
            close, snaps = generate_synthetic_option_chain(
                trading_days=int(cls.cfg["data"]["trading_days"]), seed=seed,
            )
            factors = build_factor_frame({"underlying_close": close, "snapshots": snaps}, cls.cfg)
            positions, journal = simulate_wheel_with_tail(
                snaps, close, factors["iv_rank"], factors["atm_iv"], factors["regime"], cls.cfg,
                delivery_prices=close.iloc[:, 0],
            )
            cls.runs.append((seed, positions, journal))

    def test_default_config_is_not_overridden(self) -> None:
        mc = margin_config_from_dict(self.cfg)
        self.assertLess(mc.new_risk_limit_calm, 1.0, "本测试的意义在于出厂预算，不得被放宽到 1.0")
        self.assertEqual(self.cfg["data"]["source"], "synthetic")

    def test_strategy_sells_short_legs_at_default_budget(self) -> None:
        for seed, positions, _journal in self.runs:
            option_cols = [c for c in positions.columns if c != PERP_COL]
            shorts = [c for c in option_cols if (positions[c] < -1e-9).any()]
            self.assertTrue(shorts, f"seed={seed}: 默认配置下 {len(positions)} 天没有卖出任何期权")

    def test_tail_protection_is_bought(self) -> None:
        bought = 0
        for _seed, positions, _journal in self.runs:
            longs = [c for c in positions.columns if c != PERP_COL and c.endswith("-P") and (positions[c] > 1e-9).any()]
            bought += bool(longs)
        self.assertGreaterEqual(bought, 2, "多数路径上应买入 Put 尾部保护")

    def test_premium_is_collected(self) -> None:
        for seed, _positions, journal in self.runs:
            self.assertGreater(journal[-1]["premium_earned"], 0.0, f"seed={seed}: 未收到任何权利金")

    def test_daily_stress_stays_within_emergency_line(self) -> None:
        mc = margin_config_from_dict(self.cfg)
        for seed, _positions, journal in self.runs:
            worst = max(row["mm_pct"] for row in journal)
            self.assertLessEqual(
                worst, mc.emergency_reduce_limit + 1e-6,
                f"seed={seed}: 压力损失 {worst:.1%} 越过紧急减仓线（strict 模式应强制减仓）",
            )

    def test_sizing_equity_tracks_nav(self) -> None:
        for seed, _positions, journal in self.runs:
            equities = {round(row["equity_btc"], 6) for row in journal}
            self.assertGreater(len(equities), 1, f"seed={seed}: 定仓权益恒定，NAV 未接入定仓")


if __name__ == "__main__":
    unittest.main()
