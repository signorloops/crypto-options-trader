"""D 24 拆分测试：delivery floor 的三个子函数各自独立验证。

- `_pair_covers`：按 width 降序贪心配对 short/long put 额度。
- `_floor_from_pairs`：被覆盖部分 = Σ covered×width/S_min。
- `_floor_uncovered`：未覆盖 short = Σ qty×(K−S_min)/S_min（S_min 处真实负债，无 equity 截断；
  硬伤审查 #1 前为 qty×K/S_min，恒多计 1 BTC/张）。

配对合法性与 scenario 路径一致：long 行权价更低且不早于 short 到期。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from models.margin import (
    MarginConfig,
    ShortLegRef,
    _floor_from_pairs,
    _floor_uncovered,
    _pair_covers,
    delivery_risk_floor_btc,
)
from models.symbols import OptionQuote

_TS = datetime(2026, 8, 24, tzinfo=UTC)
SPOT = 100_000.0
# 固定 −90% 计价点（crash_min_shock = crash_max_shock = 0.9 复现旧口径），
# 让手算数字与 P0-1 基准场景保持可比。
LEGACY_DEPTH_MC = MarginConfig(crash_min_shock=0.9, crash_max_shock=0.9)
S_MIN = SPOT * (1.0 - 0.9)  # 10_000


def _put(symbol: str, expiry: str, strike: float) -> OptionQuote:
    return OptionQuote(symbol, "BTC", expiry, strike, "P",
                       mark_price=0.01, delta=-0.25, timestamp=_TS)


def _short(expiry: str, strike: float, qty: float) -> ShortLegRef:
    return ShortLegRef(_put(f"BTC-{expiry}-{int(strike)}-P", expiry, strike), qty)


def _long(expiry: str, strike: float, qty: float) -> tuple[OptionQuote, float]:
    return (_put(f"BTC-{expiry}-{int(strike)}-P", expiry, strike), qty)


class PairCoversTest(unittest.TestCase):
    """_pair_covers：贪心配对、竞争分配、合法性与余量语义。"""

    def test_single_short_single_long_full_cover(self) -> None:
        # short 90k 1.0 张 + long 50k 1.0 张（同到期）：全额覆盖，无余量
        pairs, uncovered = _pair_covers(
            [_short("20260731", 90_000, 1.0)],
            [_long("20260731", 50_000, 1.0)],
        )
        self.assertEqual(pairs, [(1.0, 40_000.0)])
        self.assertEqual(uncovered, {(90_000.0, "20260731"): 0.0})

    def test_multiple_shorts_compete_for_same_long_widest_first(self) -> None:
        # 两个 short（95k / 90k）竞争同一 long 50k 0.6 张：width 降序贪心
        # 先喂 95k（width=45k），覆盖 0.6 张；90k 剩 0.4 张全裸。
        pairs, uncovered = _pair_covers(
            [_short("20260731", 95_000, 1.0), _short("20260731", 90_000, 1.0)],
            [_long("20260731", 50_000, 0.6)],
        )
        self.assertEqual(pairs, [(0.6, 45_000.0)])
        self.assertEqual(uncovered, {(95_000.0, "20260731"): 0.4,
                                     (90_000.0, "20260731"): 1.0})

    def test_no_long_all_uncovered(self) -> None:
        # 无 long：所有 short put 全额进入未覆盖余量
        pairs, uncovered = _pair_covers(
            [_short("20260731", 90_000, 1.5)], [],
        )
        self.assertEqual(pairs, [])
        self.assertEqual(uncovered, {(90_000.0, "20260731"): 1.5})

    def test_long_expiring_before_short_is_rejected(self) -> None:
        # long 20260731 先于 short 20260925 到期 → 不构成覆盖（到期守卫）
        pairs, uncovered = _pair_covers(
            [_short("20260925", 90_000, 1.0)],
            [_long("20260731", 50_000, 1.0)],
        )
        self.assertEqual(pairs, [])
        self.assertEqual(uncovered, {(90_000.0, "20260925"): 1.0})

    def test_same_expiry_cover_is_allowed(self) -> None:
        # 同日到期（long 不早于 short）构成合法覆盖
        pairs, _ = _pair_covers(
            [_short("20260731", 90_000, 1.0)],
            [_long("20260731", 85_000, 1.0)],
        )
        self.assertEqual(pairs, [(1.0, 5_000.0)])

    def test_same_strike_long_does_not_cover(self) -> None:
        # long 行权价须严格更低（width > 0）；同价「配对」width=0 不参与
        pairs, uncovered = _pair_covers(
            [_short("20260731", 90_000, 1.0)],
            [_long("20260731", 90_000, 1.0)],
        )
        self.assertEqual(pairs, [])
        self.assertEqual(uncovered, {(90_000.0, "20260731"): 1.0})

    def test_duplicate_leg_keys_aggregate(self) -> None:
        # 同 (strike, expiry) 的两笔 short 腿合并额度后再贪心
        pairs, uncovered = _pair_covers(
            [_short("20260731", 90_000, 0.4), _short("20260731", 90_000, 0.6)],
            [_long("20260925", 50_000, 0.8)],
        )
        self.assertEqual(pairs, [(0.8, 40_000.0)])
        self.assertAlmostEqual(uncovered[(90_000.0, "20260731")], 0.2)


class FloorFromPairsTest(unittest.TestCase):
    """_floor_from_pairs：Σ covered×width/S_min。"""

    def test_empty_pairs_zero(self) -> None:
        self.assertEqual(_floor_from_pairs([], S_MIN), 0.0)

    def test_single_pair(self) -> None:
        # 1.0 张 × 40_000 / 10_000 = 4.0 BTC（P0-1 基准场景）
        self.assertAlmostEqual(_floor_from_pairs([(1.0, 40_000.0)], S_MIN), 4.0)

    def test_partial_cover_scales_linearly(self) -> None:
        # 0.6 张 × 45_000 / 10_000 = 2.7；0.25 张 × 8_000 / 10_000 = 0.2
        floor = _floor_from_pairs([(0.6, 45_000.0), (0.25, 8_000.0)], S_MIN)
        self.assertAlmostEqual(floor, 2.9)


class FloorUncoveredTest(unittest.TestCase):
    """_floor_uncovered：Σ qty×K/S_min，不加 equity 截断。"""

    def test_no_uncovered_zero(self) -> None:
        self.assertEqual(_floor_uncovered({}, S_MIN), 0.0)
        self.assertEqual(_floor_uncovered({(90_000.0, "20260731"): 0.0}, S_MIN), 0.0)

    def test_divergent_liability_no_equity_cap(self) -> None:
        # 1.0 张 × (90_000 − 10_000) / 10_000 = 8.0 BTC ≫ equity 1.0，不得被截断
        floor = _floor_uncovered({(90_000.0, "20260731"): 1.0}, S_MIN)
        self.assertAlmostEqual(floor, 8.0)

    def test_uncovered_floor_equals_true_liability_not_k_over_s(self) -> None:
        # 回归（硬伤审查 #1）：旧 K/S_min 比真实负债 (K−S)/S 恒多 1 BTC/张
        from models.option_math import option_payoff_btc

        s_min = 57_500.0  # 持有期深度下的典型计价点（−42.5%）
        floor = _floor_uncovered({(87_500.0, "20261006"): 1.0}, s_min)
        self.assertAlmostEqual(floor, option_payoff_btc(s_min, 87_500.0, "P"))

    def test_otm_at_crash_point_contributes_zero(self) -> None:
        # 计价点仍高于行权价（浅崩）：未覆盖腿在该点 OTM，负债为 0 而非 K/S
        self.assertEqual(_floor_uncovered({(50_000.0, "20260731"): 1.0}, 70_000.0), 0.0)

    def test_multiple_legs_sum_by_strike(self) -> None:
        floor = _floor_uncovered(
            {(95_000.0, "20260731"): 0.4, (90_000.0, "20260731"): 1.0}, S_MIN,
        )
        self.assertAlmostEqual(floor, (0.4 * (95_000 - S_MIN) + (90_000 - S_MIN)) / S_MIN)


class OrchestrationParityTest(unittest.TestCase):
    """拆分后 delivery_risk_floor_btc 的编排求和与手算一致。"""

    def test_composed_floor_equals_parts(self) -> None:
        short_hi, short_lo = _short("20260731", 95_000, 1.0), _short("20260731", 90_000, 1.0)
        wing = _put("BTC-20260925-50000-P", "20260925", 50_000)
        floor = delivery_risk_floor_btc(
            [short_hi, short_lo], spot=SPOT, tail=wing, tail_contracts=0.6, mc=LEGACY_DEPTH_MC,
        )
        pairs, uncovered = _pair_covers(
            [short_hi, short_lo], [(wing, 0.6)],
        )
        expected = _floor_from_pairs(pairs, S_MIN) + _floor_uncovered(uncovered, S_MIN)
        self.assertAlmostEqual(floor, expected)
        # 手算：covered 0.6×45k/S_min + uncovered 0.4×(95k−S_min)/S_min + 1.0×(90k−S_min)/S_min
        self.assertAlmostEqual(
            floor, (0.6 * 45_000 + 0.4 * (95_000 - S_MIN) + (90_000 - S_MIN)) / S_MIN,
        )

    def test_default_floor_prices_at_horizon_scaled_crash_point(self) -> None:
        # ADR D-6：默认计价点由短腿剩余期限决定，而非固定 −90%
        from models.margin import crash_floor_spot

        short = _short("20260731", 90_000, 1.0)  # 2026-08-24 时间戳 → 已到期 → T 取 1 天地板
        s_min = crash_floor_spot([short], SPOT)
        self.assertAlmostEqual(s_min, SPOT * (1.0 - MarginConfig().crash_min_shock))
        floor = delivery_risk_floor_btc([short], spot=SPOT)
        self.assertAlmostEqual(floor, (90_000 - s_min) / s_min)

    def test_non_positive_spot_returns_zero(self) -> None:
        self.assertEqual(delivery_risk_floor_btc([], spot=0.0), 0.0)


if __name__ == "__main__":
    unittest.main()
