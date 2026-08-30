"""strategy/ 六个生产模块的最小专属测试（突变测试曾证实零覆盖）。"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

import pandas as pd

from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.signals import detect_carcass, detect_trend, drawdown_put_targets, iv_contract_multiplier, prefer_tenor
from strategy.tail import should_roll_tail


def _quote(symbol, strike, opt_type, *, bid=None, ask=None, mark_iv=None, dte_days=30):
    ts = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
    expiry = (ts + timedelta(days=dte_days)).strftime("%Y%m%d")
    return OptionQuote(
        symbol, "BTC", expiry, strike, opt_type,
        bid_price=bid, ask_price=ask, mark_price=(bid + ask) / 2 if bid and ask else None,
        mark_iv=mark_iv, timestamp=ts,
    )


class TrendTest(unittest.TestCase):
    def test_up_down_flat(self):
        up = pd.Series([100.0] * 9 + [105.0])  # +5% over 10 days
        down = pd.Series([100.0] * 9 + [95.0])
        flat = pd.Series([100.0] * 10)
        self.assertEqual(detect_trend(up), "up")
        self.assertEqual(detect_trend(down), "down")
        self.assertEqual(detect_trend(flat), "range")


class CarcassTest(unittest.TestCase):
    def test_thin_book_high_iv_triggers(self):
        ts = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
        # 薄盘口：bid/ask 价差 > 8%
        q = _quote("BTC-260712-100000-P", 100_000, "P", bid=0.01, ask=0.02, mark_iv=1.5, dte_days=2)
        snap = OptionChainSnapshot("test", "BTC", ts, [q])
        self.assertTrue(detect_carcass(snap, 100_000, 1.5, iv_min_pct=100.0, spread_min_pct=0.08))
        # 厚盘口：不触发
        q2 = _quote("BTC-260712-100000-P", 100_000, "P", bid=0.01, ask=0.0101, mark_iv=1.5, dte_days=2)
        snap2 = OptionChainSnapshot("test", "BTC", ts, [q2])
        self.assertFalse(detect_carcass(snap2, 100_000, 1.5, iv_min_pct=100.0, spread_min_pct=0.08))
        # IV 不足：不触发
        self.assertFalse(detect_carcass(snap, 100_000, 0.5, iv_min_pct=100.0, spread_min_pct=0.08))


class VolAttributeTest(unittest.TestCase):
    def test_prefer_tenor(self):
        self.assertTrue(prefer_tenor("daily", "daily"))
        self.assertFalse(prefer_tenor("weekly", "daily"))
        self.assertTrue(prefer_tenor("daily", "both"))
        self.assertTrue(prefer_tenor("weekly", "both"))


class IVSizingTest(unittest.TestCase):
    def test_bands(self):
        # iv_percent 把小数形式（<5）乘 100；档位按百分数判定。
        # 审计 #14 合并时发现：本文件自 0197481 创建起第 1/4 行断言即与实现
        # 矛盾（None→默认 50 落 [50,80) 档 1.0×；60 同档），从未通过过——
        # 历次「全绿」报告失实。以实现的档位表为事实源修正断言。
        self.assertEqual(iv_contract_multiplier(None), 1.0)    # 无 IV → 默认 50 → [50,80) 档 1.0×
        self.assertEqual(iv_contract_multiplier(0.25), 0.25)   # 25 < 30 → 0.25×
        self.assertEqual(iv_contract_multiplier(0.35), 0.5)    # 35 ∈ [30,50) → 0.5×
        self.assertEqual(iv_contract_multiplier(0.60), 1.0)    # 60 ∈ [50,80) → 1.0×
        self.assertEqual(iv_contract_multiplier(1.00), 1.5)    # 100 ∈ [80,250) → 1.5×
        self.assertEqual(iv_contract_multiplier(3.00), 3.0)    # 300 ≥ 250 → carcass_max_mult
        self.assertEqual(iv_contract_multiplier(0.25, carcass=True), 3.0)  # 捡尸体顶格


class RolloverTest(unittest.TestCase):
    def test_thin_book_rejected(self):
        current = _quote("BTC-260717-80000-P", 80_000, "P", bid=0.01, ask=0.0105, mark_iv=0.5)
        # 候选盘口价差 20% > 12% 阈值
        candidate = _quote("BTC-260925-60000-P", 60_000, "P", bid=0.01, ask=0.012, mark_iv=0.5)
        ok, reason = should_roll_tail(current, candidate, 1.0, 0.1)
        self.assertFalse(ok)
        self.assertIn("盘口", reason)

    def test_normal_roll_accepted(self):
        current = _quote("BTC-260717-80000-P", 80_000, "P", bid=0.01, ask=0.0105, mark_iv=0.5)
        candidate = _quote("BTC-260925-60000-P", 60_000, "P", bid=0.01, ask=0.0105, mark_iv=0.5)
        ok, _reason = should_roll_tail(current, candidate, 1.0, 0.1)
        self.assertTrue(ok)


class DrawdownPutsTest(unittest.TestCase):
    def test_ladder(self):
        self.assertEqual(drawdown_put_targets(-0.02), [])           # 浅回撤不卖
        self.assertEqual(drawdown_put_targets(-0.05), [("P", 3), ("P", 7)])  # 中回撤
        self.assertEqual(drawdown_put_targets(-0.10), [("P", 2), ("P", 3)])  # 深回撤
        self.assertEqual(drawdown_put_targets(-0.15), [("P", 1)])     # 极深回撤只卖日权


if __name__ == "__main__":
    unittest.main()
