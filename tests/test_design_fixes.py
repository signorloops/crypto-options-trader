"""设计审查修复回归：force_hedge 负余额上限 + 保证金双层门控一致。"""

from __future__ import annotations

import unittest

from models.margin import MarginConfig
from strategy.premium_pool import PremiumPool
from strategy.tail import TailConfig


class ForceHedgeCapTest(unittest.TestCase):
    def test_force_debit_capped_respects_max_overdraft(self) -> None:
        pool = PremiumPool()
        pool.credit(0.01, "seed", "2026-01-01")
        # 透支上限 0.005，需要 0.02 → 实际只能扣 0.01 + 0.005 = 0.015
        actual = pool.force_debit_capped(0.02, "hedge", "2026-01-02", max_overdraft=0.005)
        self.assertAlmostEqual(actual, 0.015)
        self.assertAlmostEqual(pool.balance_btc, -0.005)
        self.assertAlmostEqual(pool.overdraft_btc, 0.005)

    def test_force_debit_capped_zero_overdraft_rejects(self) -> None:
        pool = PremiumPool()
        pool.credit(0.01, "seed", "2026-01-01")
        # 上限 0 → 只能扣余额 0.01
        actual = pool.force_debit_capped(0.02, "hedge", "2026-01-02", max_overdraft=0.0)
        self.assertAlmostEqual(actual, 0.01)
        self.assertAlmostEqual(pool.balance_btc, 0.0)
        self.assertAlmostEqual(pool.overdraft_btc, 0.0)

    def test_force_debit_capped_full_balance(self) -> None:
        pool = PremiumPool()
        pool.credit(0.05, "seed", "2026-01-01")
        actual = pool.force_debit_capped(0.02, "hedge", "2026-01-02", max_overdraft=0.01)
        self.assertAlmostEqual(actual, 0.02)
        self.assertAlmostEqual(pool.balance_btc, 0.03)
        self.assertAlmostEqual(pool.overdraft_btc, 0.0)

    def test_tail_config_has_max_negative_premium(self) -> None:
        cfg = TailConfig()
        self.assertTrue(hasattr(cfg, "max_negative_premium_btc"))
        self.assertEqual(cfg.max_negative_premium_btc, 0.0)


class MarginGateConsistencyTest(unittest.TestCase):
    def test_effective_mm_cap_is_max_of_both_gates(self) -> None:
        mc = MarginConfig(
            new_risk_limit_calm=0.10,
            new_risk_limit_volatile=0.05,
            emergency_reduce_limit=1.0,
        )
        # effective = max(new_risk, emergency) = max(0.10, 1.0) = 1.0
        self.assertAlmostEqual(mc.effective_mm_cap_for("normal"), 1.0)
        self.assertAlmostEqual(mc.effective_mm_cap_for("volatile"), 1.0)

    def test_effective_mm_cap_respects_new_risk_when_higher(self) -> None:
        mc = MarginConfig(
            new_risk_limit_calm=0.50,
            emergency_reduce_limit=0.30,
        )
        # effective = max(0.50, 0.30) = 0.50
        self.assertAlmostEqual(mc.effective_mm_cap_for("normal"), 0.50)


if __name__ == "__main__":
    unittest.main()
